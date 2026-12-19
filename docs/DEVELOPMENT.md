# Working on this repository

Things that slowed or misled agents working here (19 December 2026). Keep this short and current.

- **Tests run in CI.** `.github/workflows/tests.yml` runs the suite on every pull request on Linux. A change is
  merged on a green `tests / pytest`. Deploying stays the maintainer's step (pull on the VPS, restart the service).
- **The checked-in `.venv` is a WSL environment.** On Windows, sync into a separate folder instead:
  `UV_PROJECT_ENVIRONMENT=<scratch folder> uv sync --extra dev`, then revert the `uv.lock` that `uv sync` may rewrite.
- **Windows is not the test platform.** About 20 tests fail on Windows on `main` (`os.sysconf`, Graphviz, systemd
  paths). Compare your branch's failing set with `main`'s instead of expecting green; CI on Linux is the gate.
- **A run that seems to hang has usually finished.** Some tests leave aiosqlite worker threads behind, and the
  interpreter waits for them after the summary. Set `CHAOSX_TEST_HARD_EXIT=1` (CI does) to exit with pytest's status.
  Write the output to a file rather than piping it through `tail` with `-x`: the full suite takes one to two minutes.
- **Line endings are LF.** Python's `Path.write_text` on Windows writes CRLF and turns a whole file into a diff;
  write bytes (`write_bytes`) or check `git diff --ignore-cr-at-eol` before committing.
- **Git Bash rewrites `rev:path` arguments.** `git show origin/main:.env.example` became an empty file once; prefix
  such commands with `MSYS_NO_PATHCONV=1`.
- **Discord allows 25 subcommands per group, and `/admin` has 25.** A new owner action goes into an existing
  subcommand (as `/admin jobs action:faults` does); `test_focus_tree_command_is_registered` catches an overflow.
- **Agent Tools results:** read `structuredContent.status`, `code` and `blockers[].code` only. The message and details
  can echo a member's input.
