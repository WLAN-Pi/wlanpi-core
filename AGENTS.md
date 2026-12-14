# Guidance for coding agents

Follow the org-wide agent guidance in [WLAN-Pi/developers](https://github.com/WLAN-Pi/developers/blob/main/agents/AGENTS.md).

Read this file before editing. Follow the pointers at the bottom before changing those areas.

## Local gates

Run these commands from the repo root before committing. Lint and format must pass on every commit.

```bash
tox -e lint         # ruff check wlanpi_core tests, then mypy wlanpi_core
tox -e formatcheck  # ruff format --check wlanpi_core tests
tox                 # py313 test suite with coverage and openapicheck
tox -e format       # rewrite files with ruff format when formatcheck fails
```

Verify every change before committing. Fill in the PR description's "How it was verified" section with the commands you ran, the output you observed, and anything you did not run.

## Non-negotiables

- Comments are default-deny: write zero comments by default. Never put issue numbers, PR numbers (`#123`, `repo#123`), or change history in code comments or docstrings. If code needs explaining, rename, extract, or simplify the code instead.
- Allowed comments: FastAPI endpoint docstrings required by OpenAPI and ruff (`D100-D106`), license headers, shebangs, and lint directives. Also allowed: `# ponytail:` notes naming a ceiling and upgrade path, `TODO` with an issue link, and external constraints marked `comment-ok: <reason>`.
- Before committing, run [.agents/skills/no-comments/SKILL.md](.agents/skills/no-comments/SKILL.md) as a separate read-only review pass over `git diff`. CI also checks added lines with `comment_lint.py` from `WLAN-Pi/developers`.
- Fix and feature PRs target `main` and never edit `debian/changelog` or `wlanpi_core/__version__.py`, never run `dch`, and never add a Debian revision (`-N`). Only release PRs touch version files.
- No walrus operator (`:=`). Write the assignment as a plain statement.
- Never hand-edit `docs/openapi.json`. Fix endpoint docstrings or `openapi_docs.py`, then regenerate with `tox -e openapi`.
- Reuse before writing: grep `wlanpi_core/utils/`, `core/`, `models/`, `schemas/`, and existing services first. Put new endpoints in existing routers under `wlanpi_core/api/api_v1/endpoints/`. Adding a new dependency requires human approval.
- Keep diffs minimal: one concern per PR, smallest diff that fixes the issue, no speculative abstraction, no config for an unchanging value, no single-caller helper. Delete over add; boring over clever.
- Document consequential architectural decisions (why, constraints, trade-offs) and remove obsolete ones.
- Stop and ask a human before creating a new top-level module or router file, or when a request could mean two different API or device behaviors. Ask first before turning a fix into a feature change (adding `null` to a response, running more commands on each request, or changing what a field means).

## Read before touching

- Local setup, auth, logs, versioning, dev-build stamping, and releases: [WORKFLOW.md](WORKFLOW.md)
- CI workflows and lint, mypy, ruff, and docstring rules: [WORKFLOW.md#code-quality](WORKFLOW.md#code-quality)
- OpenAPI regeneration and pinned dependency rules: [WORKFLOW.md#openapi-docs](WORKFLOW.md#openapi-docs)
- Radio scans, monitors, namespaces, and API rate-limit constraints: [WORKFLOW.md#device-behavior](WORKFLOW.md#device-behavior)
- PR sizing, commit splitting, unit test rules, and documentation style: [CONTRIBUTING.md](CONTRIBUTING.md)
- Pre-commit comment-killer pass: [.agents/skills/no-comments/SKILL.md](.agents/skills/no-comments/SKILL.md)
