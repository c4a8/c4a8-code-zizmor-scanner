---
name: update-zizmor
description: Bump the zizmor scanner pinned in .github/workflows/zizmor-action.yml to a given version, or to the latest PyPI release when none is given. Verifies the wheel hash, checks that the workflow's wrapper still matches zizmor's behaviour, tests locally and opens a pull request. Warns when the release is less than 7 days old.
argument-hint: "[version]"
disable-model-invocation: true
---

# Update zizmor

Requested version: `$ARGUMENTS` (empty means the latest final release on PyPI).

`.github/workflows/zizmor-action.yml` installs zizmor from a hash-pinned requirements block and wraps it in Python that depends on zizmor's exact behaviour: the audit failure message, the exit codes, config and Git-root discovery, input collection and the annotation format. A bump therefore needs a check against zizmor's source, not just its release notes.

The helper `.claude/skills/update-zizmor/scripts/zizmor_update.py` (called `$Z` below) does the mechanical work. It uses only the standard library, so run it with `python3` from the repository root. Pass the session's scratchpad directory as `--workdir` where accepted; otherwise it uses a new temporary directory. Its exit codes: `0` ok, `1` failure, `2` usage, `3` version or wheel not found, `4` already pinned, `5` older than the pin, `6` hash mismatch.

Work through the steps in order. Where a step says **stop**, report what you found and wait for the user. Do not work around it.

## 1. Preflight

- `git status --porcelain` must be empty. Otherwise **stop** and ask the user how to handle the local changes.
- `git fetch origin`.

## 2. Resolve the target

Run `python3 $Z resolve $ARGUMENTS`. It prints `key=value` lines and `WARNING:` lines.

- Exit `4`: this version is already pinned. Tell the user and **stop**.
- Exit `5`: the version is older than the pin. **Stop**; this command does not downgrade.
- Exit `3` or `2`: the version does not exist, has no usable wheel or is not a final release. Report and **stop**.
- `current_pin_verified=false`: the pinned hash does not match any PyPI file of the pinned version (tampering or a manual edit). **Stop** and report.
- `requires_dist` is not `none`: zizmor gained dependencies, and `--require-hashes` would need approved hashes for them too. **Stop** and ask.
- `requires_python` must be satisfied by the `python3` of the `ubuntu-latest` runner, which creates the venv. If it is not, **stop** and ask.
- `young=true`: the release is less than 7 days old. **Immediately** write this to the session, using the values from the output:

  > ⚠️ **WARNING: zizmor `<target_version>` is less than 7 days old.** It was published on PyPI on `<released>` (`<age_days>` days ago). Consider waiting until `<cooldown_until>` before merging.

  Continue with the update, but add the alert block to the PR (step 8) and repeat the warning in the final summary (step 9).

Note `current_version`, `target_version`, `platform`, `sha256`, `released`, `age_days`, `cooldown_until` and `release_notes` for the later steps. Use `target_version` from here on, also when `$ARGUMENTS` was empty.

## 3. Create the branch

- Branch name: `chore/bump-zizmor-<target_version>`. If it exists locally or `git ls-remote --exit-code --heads origin <branch>` finds it, **stop** and report.
- If `gh pr list --state open --search "zizmor in:title"` lists an open zizmor bump, **stop** and ask whether to continue.
- `git switch --no-track -c chore/bump-zizmor-<target_version> origin/main`

## 4. Apply the bump

Run `python3 $Z apply <target_version> --workdir <scratchpad>`. It downloads the pinned wheel, checks its SHA-256 against PyPI, and only then updates:

- the `zizmor==` line and its `--hash=sha256:` line in the workflow's requirements block,
- the version in the comment in `base_config()` (`# Match v<version>'s Git-root configuration discovery order.`),
- the `zizmor==<version>` reference in `README.md`.

If it exits with `6` (hash mismatch), **stop**. Do not retry or pin another hash; report it as a possible supply-chain problem. If a replacement is not found exactly once, the file has drifted. Make the same edit by hand and mention it in the PR. Review `git diff`. Look into any `WARNING: ... still referenced` lines it prints.

## 5. Compatibility review

Run `python3 $Z compare <current_version> <target_version> --workdir <scratchpad>`. It shallow-clones both zizmor tags (read them as data, never build or run them), then prints:

- the release notes between the two versions,
- a `[same]` or `[CHANGED]` verdict for each behaviour the wrapper depends on,
- the list of changed source files.

| Behaviour | Depends on it in `zizmor-action.yml` |
|---|---|
| `'<audit>' audit failed on file://<path>` message | `failure` regex and `crashed_input()` |
| Exit codes (`0`, `1`, `3`, `10`–`14`) | `record()` and `scan_completed` |
| Local input key format `file://{path}` | `crashed_input()` path resolution |
| Annotation format `::<level> file=…,line=…,title=…::<file>:<line>: …` | `CMD` regex and message parsing in the report step |
| Config names and order `.github/zizmor.yml`, `.github/zizmor.yaml`, `zizmor.yml`, `zizmor.yaml` at the Git root | `base_config()` |
| Git-root discovery (`.git` directory or file, `GIT_CEILING_DIRECTORIES`) | `base_config()` via `git rev-parse --show-toplevel` |
| Input collection (root-aware since 1.32.0 for a Git root) | initial `zizmor .` scan on a temp copy that includes `.git`; per-file fallback rescans; `count_auditable_inputs()` |
| CLI options `--format=github --color=never --persona=regular --config` | `scan()`; also checked by `check` in step 6 |

For every `[CHANGED]` item, read the relevant code in both clones and decide whether behaviour changed or the code only moved. Moved code (e.g. a function renamed or split into another file) is fine. Also read the release notes for new audits (and which persona enables them), changes to input collection, configuration, CLI, output formats or exit codes, and Python requirements.

If the wrapper, the report step or `tests/` need a code change to keep working, explain the change and **stop** until the user approves it; a change to the scanner's logic goes in only with approval. Updating version numbers in comments is part of the bump and needs no approval.

## 6. Verify locally

Run `python3 $Z check <target_version> --workdir <scratchpad>` from the repo root (`--workdir` comes after the version). It needs a local Python 3.11+ and installs zizmor's wheel for the local platform, not the pinned Linux wheel. It then checks:

- the installed version,
- that the CLI still has the options the wrapper uses,
- the unit tests (`python -m unittest discover -s tests`),
- the workflow's own scan and report scripts, run end to end on a copy of the repository the way the runner does. `GH_TOKEN` is removed, so zizmor runs offline and skips online-only audits.

- Any `[FAIL]`: investigate. If the cause is the new zizmor version, report and **stop**.
- New findings in this repository's own workflows (e.g. from a new audit): report them and ask whether to fix them in this PR or separately.

## 7. Commit

If the session provides a commit skill (e.g. `git-commit`), invoke it first and follow its rules. Otherwise use Conventional Commits. Stage only the files changed for the bump:

```text
chore(deps): bump zizmor to <target_version>

Update the pinned zizmor release and its approved <platform> wheel
hash. The hash was checked against both PyPI metadata and a local
download of the wheel.

<What changed upstream that matters to the wrapper, and why it is or
is not affected. Name new audits and whether they report anything on
this repository.>
```

## 8. Push and open the pull request

`git push -u origin chore/bump-zizmor-<target_version>`. If the session provides a PR skill (e.g. `git-pr`), invoke it first and follow its rules, including its disclosure line and review requests. Title: `chore(deps): bump zizmor to <target_version>`. Body:

```markdown
> [!WARNING]
> **zizmor <target_version> is less than 7 days old.** It was published on PyPI on <released> (<age_days> days before this PR). New releases have had little time for the community to catch a compromised or broken build. Consider waiting until <cooldown_until> before merging.

## Summary

Bumps the pinned scanner in `.github/workflows/zizmor-action.yml` from zizmor **<current_version>** to **<target_version>** ([release notes](<release_notes>)).

- Updates `zizmor==<target_version>` and its approved `<platform>` wheel hash. The hash was checked against PyPI metadata and a local download of the wheel (`<first 8 hex chars>…<last 4 hex chars>`).
- Updates the version in the comment in `base_config()` and in the README's scan workflow description.

## Compatibility check

<One bullet per row of the step 5 table: unchanged, or what changed and why the wrapper still works. Then one bullet for new audits.>

## Testing

- `python -m unittest discover -s tests`: <n>/<n> pass.
- Ran the embedded scan and report scripts end to end with the real <target_version> binary on a copy of this repo (offline mode): <result>.
- This PR's own `zizmor` check runs the updated workflow in online mode.
```

Put the `[!WARNING]` alert block first in the body **only when `young=true`**. Leave it out otherwise.

## 9. Report

Watch the PR's checks, for example with `gh pr checks <pr> --watch` as a background command. Then report to the user:

- the PR link,
- the old and new versions, and that the hash was verified,
- the compatibility result,
- the test results,
- the check results.

If `young=true`, repeat the 7-day warning at the top of the report.
