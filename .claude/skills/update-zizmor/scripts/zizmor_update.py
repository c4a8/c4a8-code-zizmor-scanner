#!/usr/bin/env python3
"""Helpers for the /update-zizmor command.

  resolve [VERSION]          Pick the target release (default: latest final
                             release on PyPI), find its wheel and check its age.
  apply VERSION              Download the wheel, verify its SHA-256 against PyPI,
                             then update the pin, hash and version references.
  compare OLD NEW            Clone both zizmor tags and report changes to the
                             behaviour the workflow's wrapper depends on.
  check VERSION              Install VERSION locally, run the unit tests and the
                             workflow's embedded scan and report end to end.

Exit codes: 0 ok, 1 failure, 2 usage, 3 version or wheel not found,
4 version already pinned, 5 version older than the pin, 6 hash mismatch.

Standard library only; runs on Python 3.9+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

REPO = Path(__file__).resolve().parents[4]
WORKFLOW = Path(".github/workflows/zizmor-action.yml")
README = Path("README.md")
PYPI = "https://pypi.org/pypi/zizmor"
SOURCE_REPO = "https://github.com/zizmorcore/zizmor.git"
NOTES_URL = "https://docs.zizmor.sh/release-notes/#"
COOLDOWN_DAYS = 7
# Used only if the pinned hash cannot be matched to a wheel on PyPI.
DEFAULT_PLATFORM = "manylinux_2_28_x86_64"

FAILED, USAGE, NOT_FOUND, UP_TO_DATE, DOWNGRADE, MISMATCH = 1, 2, 3, 4, 5, 6

PIN = re.compile(
    r"zizmor==(?P<version>[^\s\\]+) \\\n\s*--hash=sha256:(?P<sha256>[0-9a-f]{64})")
STABLE = re.compile(r"^\d+(\.\d+)*$")

# Behaviour the wrapper in zizmor-action.yml relies on. Each entry lists
# marker strings; the matching source lines of both versions are compared.
# Identical lines are a tripwire, not a proof: still read the release notes.
INVARIANTS = [
    ("audit failure message parsed by crashed_input()", ["audit failed on"]),
    ("exit codes handled by record()", ["ExitCode::from(", "ExitCode::FAILURE"]),
    ("file:// input key format parsed by crashed_input()", ['"file://{']),
    ("annotation format parsed by the report step", ["file={filepath}"]),
    ("config file names mirrored by base_config()", ["zizmor.yml", "zizmor.yaml"]),
    ("Git-root discovery mirrored by base_config()",
     ['join(".git")', "GIT_CEILING_DIRECTORIES"]),
    ("input collection mirrored by count_auditable_inputs()",
     ['"action.yml"', '"dependabot.yml"', ".pre-commit-config.yaml",
      ".pre-commit-hooks.yaml", '.github/workflows"']),
]

EXTRACT_SCRIPTS = r'''
import sys, yaml
steps = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["jobs"]["zizmor"]["steps"]
for step_id in ("zizmor", "report"):
    run = next(step["run"] for step in steps if step.get("id") == step_id)
    body = run.split("<<'PYEOF'\n", 1)[1].rsplit("PYEOF", 1)[0]
    with open(f"{sys.argv[2]}/{step_id}.py", "w", encoding="utf-8") as f:
        f.write(body)
'''


class Fail(Exception):
    def __init__(self, message, code=FAILED):
        super().__init__(message)
        self.code = code


def fetch_json(url):
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise Fail(f"{url}: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise Fail(f"{url}: {e.reason}")


def run(cmd, **kwargs):
    return subprocess.run([str(c) for c in cmd], text=True, capture_output=True, **kwargs)


def vkey(version):
    return tuple(int(part) for part in version.split("."))


def normalize(version):
    version = version.strip()
    version = version[1:] if version.startswith("v") else version
    if not STABLE.match(version):
        raise Fail(f"'{version}' is not a final release version like 1.33.1", USAGE)
    return version


def platform_of(filename):
    # name-version-pytag-abitag-platform.whl
    return filename[:-4].rsplit("-", 1)[-1] if filename.endswith(".whl") else None


def utc(timestamp):
    return dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def workdir(path):
    if path:
        directory = Path(path).resolve() / "update-zizmor"
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory = Path(tempfile.mkdtemp(prefix="update-zizmor-"))
    print(f"workdir={directory}")
    return directory


def read_pin(repo):
    text = (repo / WORKFLOW).read_text(encoding="utf-8")
    pins = list(PIN.finditer(text))
    if len(pins) != 1:
        raise Fail(f"expected one hashed zizmor pin in {WORKFLOW}, found {len(pins)}")
    return pins[0]["version"], pins[0]["sha256"]


def resolve(repo, requested):
    current, current_sha = read_pin(repo)
    index = fetch_json(f"{PYPI}/json")
    if index is None:
        raise Fail("zizmor was not found on PyPI")
    releases = index["releases"]
    warnings = []

    # Keep pinning the same wheel flavour as today, and make sure today's
    # pin really is a PyPI artifact of the pinned version.
    platform, pin_verified = DEFAULT_PLATFORM, False
    for file in releases.get(current, []):
        if file["digests"]["sha256"] == current_sha:
            platform, pin_verified = platform_of(file["filename"]) or DEFAULT_PLATFORM, True
    if not pin_verified:
        warnings.append(f"the pinned hash {current_sha} does not match any file of zizmor "
                        f"{current} on PyPI; falling back to the {platform} wheel")

    if requested:
        target = normalize(requested)
        if target not in releases:
            raise Fail(f"zizmor {target} does not exist on PyPI", NOT_FOUND)
    else:
        stable = [v for v, files in releases.items()
                  if STABLE.match(v) and any(not f.get("yanked") for f in files)]
        target = max(stable, key=vkey)

    wheel = next((f for f in releases[target] if not f.get("yanked")
                  and platform_of(f["filename"]) == platform), None)
    if wheel is None:
        raise Fail(f"zizmor {target} has no non-yanked {platform} wheel on PyPI", NOT_FOUND)
    meta = (fetch_json(f"{PYPI}/{target}/json") or {}).get("info", {})

    released = utc(wheel["upload_time_iso_8601"])
    age = dt.datetime.now(dt.timezone.utc) - released
    young = age < dt.timedelta(days=COOLDOWN_DAYS)
    cooldown_until = released + dt.timedelta(days=COOLDOWN_DAYS)
    if young:
        warnings.append(
            f"zizmor {target} was published {age.total_seconds() / 86400:.1f} days ago "
            f"({iso(released)}), less than {COOLDOWN_DAYS} days. Consider waiting until "
            f"{iso(cooldown_until)} before merging.")
    requires_dist = meta.get("requires_dist") or []
    if requires_dist:
        warnings.append("zizmor now declares dependencies (" + ", ".join(requires_dist) +
                        "); --require-hashes needs approved hashes for them as well")

    if vkey(target) == vkey(current):
        status = "up-to-date"
    elif vkey(target) < vkey(current):
        status = "downgrade"
    else:
        status = "update"
    return {
        "status": status,
        "current_version": current,
        "current_sha256": current_sha,
        "current_pin_verified": str(pin_verified).lower(),
        "platform": platform,
        "target_version": target,
        "wheel": wheel["filename"],
        "sha256": wheel["digests"]["sha256"],
        "url": wheel["url"],
        "released": iso(released),
        "age_days": f"{age.total_seconds() / 86400:.1f}",
        "young": str(young).lower(),
        "cooldown_until": iso(cooldown_until),
        "requires_python": meta.get("requires_python") or "unspecified",
        "requires_dist": ", ".join(requires_dist) or "none",
        "release_notes": NOTES_URL + target.replace(".", ""),
        "warnings": warnings,
    }


def emit(info):
    for key, value in info.items():
        if key != "warnings":
            print(f"{key}={value}")
    for warning in info["warnings"]:
        print(f"WARNING: {warning}")


def cmd_resolve(args):
    info = resolve(args.repo, args.version)
    emit(info)
    return {"update": 0, "up-to-date": UP_TO_DATE, "downgrade": DOWNGRADE}[info["status"]]


def cmd_apply(args):
    info = resolve(args.repo, args.version)
    emit(info)
    if info["status"] != "update":
        raise Fail(f"nothing to apply: status is {info['status']}",
                   UP_TO_DATE if info["status"] == "up-to-date" else DOWNGRADE)

    # Verify the exact artifact before touching any file.
    destination = workdir(args.workdir) / "wheel" / info["wheel"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with urllib.request.urlopen(info["url"], timeout=300) as response, destination.open("wb") as out:
        for chunk in iter(lambda: response.read(1 << 20), b""):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != info["sha256"]:
        raise Fail(f"downloaded {info['wheel']} has sha256 {digest.hexdigest()}, "
                   f"PyPI lists {info['sha256']}; nothing was changed", MISMATCH)
    print(f"verified={destination} sha256={digest.hexdigest()}")

    old, new = info["current_version"], info["target_version"]
    edits = {
        WORKFLOW: [
            (f"zizmor=={old} \\\n", f"zizmor=={new} \\\n"),
            (f"--hash=sha256:{info['current_sha256']}", f"--hash=sha256:{info['sha256']}"),
            (f"# Match v{old}'s Git-root", f"# Match v{new}'s Git-root"),
        ],
        README: [(f"`zizmor=={old}`", f"`zizmor=={new}`")],
    }
    updated = {}
    for path, pairs in edits.items():
        text = (args.repo / path).read_text(encoding="utf-8")
        for before, after in pairs:
            count = text.count(before)
            if count != 1:
                raise Fail(f"{path}: expected one occurrence of {before!r}, found {count}; "
                           "nothing was changed")
            text = text.replace(before, after)
        updated[path] = text
    for path, text in updated.items():
        (args.repo / path).write_text(text, encoding="utf-8")
        print(f"updated={path}")

    leftovers = run(["git", "-C", args.repo, "grep", "-n", "-F", "-e", old, "--",
                     ".", ":(exclude).claude"])
    for line in leftovers.stdout.splitlines():
        print(f"WARNING: {old} still referenced: {line}")
    return 0


def clone(directory, version):
    destination = directory / f"zizmor-src-{version}"
    if not (destination / "crates").is_dir():
        shutil.rmtree(destination, ignore_errors=True)
        result = run(["git", "-c", "advice.detachedHead=false", "clone", "-q", "--depth", "1",
                      "--branch", f"v{version}", SOURCE_REPO, destination])
        if result.returncode:
            raise Fail(f"cloning zizmor v{version} failed: {result.stderr.strip()}")
    return destination


def source_files(tree):
    base = tree / "crates/zizmor/src"
    return {p.relative_to(base).as_posix(): p for p in base.rglob("*.rs")}


def grep(tree, markers):
    hits = {}
    for relative, path in sorted(source_files(tree).items()):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if any(marker in line for marker in markers):
                hits.setdefault(line.strip(), relative)
    return hits


def cmd_compare(args):
    old, new = normalize(args.old), normalize(args.new)
    directory = workdir(args.workdir)
    trees = {version: clone(directory, version) for version in (old, new)}
    print(f"old_source={trees[old]}\nnew_source={trees[new]}")

    print(f"\n=== release notes after {old} up to {new} ({NOTES_URL}) ===")
    notes = (trees[new] / "docs/release-notes.md").read_text(encoding="utf-8").splitlines()
    try:
        start = notes.index(f"## {new}")
        end = next((i for i in range(start, len(notes)) if notes[i] == f"## {old}"), len(notes))
        print("\n".join(notes[start:end]).rstrip())
    except ValueError:
        print(f"section '## {new}' not found; read {trees[new] / 'docs/release-notes.md'}")

    print("\n=== behaviour the wrapper depends on ===")
    changed = 0
    for label, markers in INVARIANTS:
        before, after = grep(trees[old], markers), grep(trees[new], markers)
        if before.keys() == after.keys():
            print(f"[same]    {label}")
            continue
        changed += 1
        print(f"[CHANGED] {label}")
        for line in sorted(before.keys() - after.keys()):
            print(f"    - {before[line]}: {line}")
        for line in sorted(after.keys() - before.keys()):
            print(f"    + {after[line]}: {line}")

    print("\n=== changed files under crates/zizmor/src ===")
    before, after = source_files(trees[old]), source_files(trees[new])
    for name in sorted(before.keys() | after.keys()):
        if name not in after:
            print(f"removed  {name}")
        elif name not in before:
            print(f"added    {name}")
        else:
            a = before[name].read_text(encoding="utf-8", errors="replace").splitlines()
            b = after[name].read_text(encoding="utf-8", errors="replace").splitlines()
            if a != b:
                diff = [l for l in difflib.unified_diff(a, b, lineterm="", n=0)
                        if l[:1] in "+-" and not l.startswith(("+++", "---"))]
                plus = sum(l.startswith("+") for l in diff)
                print(f"modified {name} (+{plus} -{len(diff) - plus})")
    print(f"\nchanged_invariants={changed}")
    return 0


def find_python():
    for name in ("python3.14", "python3.13", "python3.12", "python3.11", "python3"):
        for path in (shutil.which(name), shutil.which(name, path="/opt/homebrew/bin:/usr/local/bin")):
            if path and run([path, "-c", "import sys; sys.exit(sys.version_info < (3, 11))"]).returncode == 0:
                return path
    return None


def cmd_check(args):
    repo, version = args.repo, normalize(args.version)
    directory = workdir(args.workdir)
    results = []

    def step(name, ok, detail=""):
        results.append(ok)
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)
        return ok

    python = find_python()
    if not python:
        raise Fail("no Python >= 3.11 found; zizmor's wheels require it")
    venv = directory / f"venv-{version}"
    venv_python = venv / "bin/python"
    if not venv_python.exists():
        created = run([python, "-m", "venv", venv])
        if created.returncode:
            raise Fail(f"creating {venv} failed: {created.stderr.strip()}")
    pyyaml = re.search(r"PyYAML==([^\s\\]+)", (repo / WORKFLOW).read_text(encoding="utf-8"))
    packages = [f"zizmor=={version}"] + ([f"PyYAML=={pyyaml.group(1)}"] if pyyaml else ["PyYAML"])
    installed = run([venv_python, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                     "--only-binary=:all:"] + packages)
    if not step("install " + " ".join(packages), installed.returncode == 0, installed.stderr.strip()):
        return FAILED

    zizmor = venv / "bin/zizmor"
    reported = run([zizmor, "--version"]).stdout.strip()
    step("zizmor --version", reported == f"zizmor {version}", reported)
    help_text = run([zizmor, "--help"]).stdout
    missing = [t for t in ("--format", "--color", "--persona", "--config", "github", "regular")
               if t not in help_text]
    step("CLI options used by the wrapper", not missing,
         "missing: " + ", ".join(missing) if missing else "")

    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    tests = run([venv_python, "-m", "unittest", "discover", "-s", "tests"], cwd=repo, env=env)
    lines = tests.stderr.strip().splitlines()
    ran = next((l for l in lines if l.startswith("Ran ")), "no tests ran")
    if not step("unit tests", tests.returncode == 0, f"{ran}, {lines[-1] if lines else ''}"):
        print(tests.stderr)

    # Run the workflow's own scan and report scripts against a copy of the
    # repository, the way the runner does. GH_TOKEN is removed, so zizmor
    # runs offline and online-only audits are skipped locally.
    e2e = directory / f"e2e-{version}"
    shutil.rmtree(e2e, ignore_errors=True)
    workspace, temp = e2e / "workspace", e2e / "runner-temp"
    shutil.copytree(repo, workspace, symlinks=True)
    temp.mkdir(parents=True)
    (temp / "zizmor-venv").symlink_to(venv.resolve())
    extracted = run([venv_python, "-I", "-c", EXTRACT_SCRIPTS, repo / WORKFLOW, e2e])
    if not step("extract scan and report scripts", extracted.returncode == 0, extracted.stderr.strip()):
        return FAILED
    for name in ("output", "summary.md"):
        (e2e / name).write_text("")
    head = run(["git", "-C", repo, "rev-parse", "HEAD"]).stdout.strip() or "0" * 40
    env.update(RUNNER_TEMP=str(temp), GITHUB_WORKSPACE=str(workspace),
               GITHUB_OUTPUT=str(e2e / "output"), GITHUB_STEP_SUMMARY=str(e2e / "summary.md"),
               GITHUB_SERVER_URL="https://github.com", GITHUB_REPOSITORY="local/check",
               GITHUB_RUN_ID="0", LINK_SHA=head)

    scan = run([venv_python, e2e / "zizmor.py"], cwd=workspace, env=env)
    print("--- scan output ---\n" + (scan.stdout + scan.stderr).rstrip())
    outputs = dict(line.split("=", 1) for line in (e2e / "output").read_text().splitlines()
                   if "=" in line)
    step("end-to-end scan completed", outputs.get("scan_completed") == "true",
         f"exit {scan.returncode}" + ("" if scan.returncode == 0 else
                                       " (10-14 = findings, 1 = scanner error)"))
    env.update(ZIZMOR_OUTCOME="success" if scan.returncode == 0 else "failure",
               SCAN_COMPLETED=outputs.get("scan_completed", ""))
    report = run([venv_python, e2e / "report.py"], cwd=workspace, env=env)
    step("report built", report.returncode == 0, report.stderr.strip())
    print("--- report ---\n" + (e2e / "summary.md").read_text().rstrip())
    return 0 if all(results) else FAILED


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=REPO,
                        help="repository root (default: the one containing this script)")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("resolve")
    sub.add_argument("version", nargs="?")
    sub.set_defaults(func=cmd_resolve)
    sub = commands.add_parser("apply")
    sub.add_argument("version")
    sub.add_argument("--workdir")
    sub.set_defaults(func=cmd_apply)
    sub = commands.add_parser("compare")
    sub.add_argument("old")
    sub.add_argument("new")
    sub.add_argument("--workdir")
    sub.set_defaults(func=cmd_compare)
    sub = commands.add_parser("check")
    sub.add_argument("version")
    sub.add_argument("--workdir")
    sub.set_defaults(func=cmd_check)
    args = parser.parse_args()
    args.repo = args.repo.resolve()
    try:
        return args.func(args)
    except Fail as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
