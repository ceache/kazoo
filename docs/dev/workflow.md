# Development Workflow

## Branches

- `master` is the released line. `next` is the integration branch for the upcoming major version (CI runs on both and on `release/*`).
- Feature work on top of `next` is reviewed as an aggregate diff: `git diff next...HEAD`.

## Judging a change

- **Judge on correctness.** "It matches `next`, upstream, or the Java client" is context, not a justification. First establish whether the behavior is correct; only then weigh the correction against the existing behavior and its compatibility cost.
- **No aliases or compatibility cruft for internal names.** When you rename, move or remove something that is not public (see [compatibility.md](compatibility.md)), update its call sites, tests and docs. Don't leave a re-export, alias or forwarding shim behind.

## Commits

- Commit messages follow the Angular convention: `<type>(<scope>): <subject>`, with an imperative, lowercase subject and no trailing period. Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `chore`. Scopes in use: `protocol`, `client`, `statemachine`, `handlers`, `tls`, `sasl`, `security`, `exceptions`, `interfaces`, `testing`, `ci`, `core`, `recipe`. Several scopes may be combined, as in `refactor(protocol,client): …`.
- Long-running feature branches are kept as a small stack of logical commits. Follow-up changes are recorded as `fixup! <original subject>` commits (`git commit --fixup=<sha>`) with a body that explains the change, and are autosquashed before merge. Target the commit that introduced the code you're changing. Only fix up commits that are not on a shared remote yet; if the target is already pushed, add a new `fix(...)` commit instead.
- Never reference review-round IDs (such as `[M-3]` or `R3.2`) in code, comments, docstrings or commit messages.
- Don't commit, push or rewrite history unless asked.

## Quality gates

- `ruff check` and `ruff format --check` (line length 79, double quotes, target `py310`), configured in `pyproject.toml`.
- `mypy` with the strict flags in `pyproject.toml` (`disallow_untyped_defs`, `warn_unreachable`, `warn_unused_ignores`, …). Don't add `# type: ignore` without a specific error code and a reason, and don't relax config for new code.
- Unit tests pass. Integration tests pass on the axes your change affects. Coverage must not drop.
- `CHANGES.md` is updated for user-visible behavior (see [compatibility.md](compatibility.md)).

## Documentation

- [design.md](design.md) and [states.md](states.md) are the internal design references. Keep them in sync with the code in the same change.
- User-facing docs are Sphinx `.rst` under `docs/` (`tox -e docs`). Sphinx only reads `.rst`, so the Markdown files in `docs/dev/` are not part of the published site.

## Stale guidance to ignore

Some older documents predate the Docker harness and the ruff/mypy tooling. Trust `tox.ini`, `pyproject.toml` and the CI workflow over them:

- `CONTRIBUTING.md` mentions `ensure-zookeeper-env.sh`, `ZOOKEEPER_PATH`, `README.rst` and `kazoo/tests/test_client.py`. None of these exist any more. Tests use the Docker harness.
- `.specify/memory/constitution.md` mentions `KazooTestHarness`/`KazooTestCase` (removed), `ensure-zookeeper-env.sh`, flake8/black (replaced by ruff), `setup.cfg` (replaced by `pyproject.toml`) and pyOpenSSL (TLS uses the stdlib `ssl`). Its principles still apply: tests with every change, real-ZooKeeper integration coverage, backward compatibility, and strict quality gates.
- `docs/testing.rst` still says "Python 3.9+". The floor is now 3.10.

## Tooling in the repo

- `.agents/skills/speckit-*` provide a spec-driven workflow (`specs/`, `.specify/`). Use them only when asked.
- Review notes and plans (such as `REVIEW*.md` and `ASYNC_PLAN.md`) are local scratch files kept untracked. Never commit them or link to them from committed files.
