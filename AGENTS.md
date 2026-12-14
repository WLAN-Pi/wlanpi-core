# Guidance for coding agents

Read this first. WORKFLOW.md covers setup, building, and releases.

## Every change

- Comments explain why, not what. Keep a comment only for what the code
  cannot show: an outside constraint with its source, a `TODO` with an issue
  link, or a `ponytail:` note. No commented-out code, banners or change
  narration. The `comment lint` CI job checks added lines with
  `comment_lint.py` from WLAN-Pi/developers; `comment-ok: <reason>` on a line
  allows a real exception.
- Prove it works: nothing is done until it is verified. Fill in the
  "How it was verified" section of the PR template with the commands you
  ran, what they showed, and what you did not run.
- Document architectural decisions that are consequential or difficult to
  infer from the code. Explain why they were made, what constraints they
  impose and when relevant, their trade-offs. Remove obsolete decisions.

## Branch and PR rules

- PRs target `main`, the only long-lived branch.
- One concern per PR: one domain router, one fix, one refactor. Size is a soft
  target: above 500 changed lines, add a `Review order` section to the
  description; above 1,000 is fine when the change is cohesive. Split only at
  real seams, never to hit a number. Put moves and formatting in separate
  commits from behavioral changes. Full policy:
  [developer guide](https://github.com/WLAN-Pi/developers/blob/main/CONTRIBUTING.md#pr-size-and-scope).
- A fix or feature pull request does not edit `debian/changelog` or
  `wlanpi_core/__version__.py`, and does not add a Debian revision (`-N`).
  Only a release pull request changes those files, and it sets both to the
  same `major.minor.patch`. The version check fails if they diverge. Do not
  run `dch` on any other pull request.
- Dev-build stamping is planned and is not live. When it is live, CI stamps
  the next patch in the build workspace as
  `X.Y.Z~dev<YYYYMMDD>.<run_id>.<run_attempt>+g<sha>`, uploads that `.deb`
  to Packagecloud `wlanpi/dev`, and does not tag it. CI does not commit the
  stamp. A release pull request
  uploads to `wlanpi/main` and tags `v<version>`. Until then, a changelog
  edit on `main` still uploads to `wlanpi/dev`. Do not edit the changelog to
  publish a fix. The procedure is
  [Land a Fix and Cut a Release](https://github.com/WLAN-Pi/developers/blob/main/RELEASING.md).

## Tooling and gates

All checks run through tox and are wired into CI workflows:
`python-lint-police.yml` (lint), `python-format-police.yml` (formatcheck),
`test-python-package.yml` (tests, which includes the OpenAPI freshness
check -- see `envlist` in `tox.ini`).

Before committing, run the gates that your change touches:

- `tox -e lint` : `ruff check wlanpi_core tests` then `mypy wlanpi_core`
- `tox -e formatcheck` : `ruff format --check wlanpi_core tests`
- `tox` : `envlist` runs both `py313` (the test suite plus coverage) and
  `openapicheck` (fails if `docs/openapi.json` is stale; see OpenAPI docs
  below). It's a normal env in `envlist`, not a conditional step someone has
  to remember to run -- a gate that's opt-in is a gate that gets skipped.

`tox -e format` rewrites the tree with `ruff format` when the check fails.

The lint and format gates must be green **on every commit**, not just at PR
time. If a gate fails on a change, fix the cause in the same change rather
than committing a red tree and planning to repair it later.

### Rules that bite

1. **mypy runs against the installed package.** The `lint` env deliberately
   omits `skip_install` so tox installs the package and its runtime deps;
   that is what lets mypy resolve `fastapi`, `sqlalchemy`, `dbus`, and so on.
   Do not add `skip_install = true` to `[testenv:lint]`, or every import
   becomes `import-not-found`.
2. **No bare generic annotations.** `mypy.ini` sets
   `disallow_any_generics`, so `dict`, `set`, `list`, and `tuple` need
   explicit type arguments. Follow the existing convention: JSON payloads are
   `dict[str, Any]`. Add `Any` to the existing `typing` import rather than a
   new import line.
3. **FastAPI endpoint docstrings are user-facing.** Each endpoint function's
   `__doc__` becomes the OpenAPI `description` for that endpoint (the route
   decorators do not set a `description=`). A missing, vague, or stale
   docstring shows up directly in the API reference. ruff enforces
   Google-convention docstrings (D100-D106 presence, D200/D205/D209/D401/D415
   format) on `wlanpi_core`; `tests/**` is exempt from the presence rules
   because test names self-describe.
4. **Line length is owned by the formatter.** `E501` is disabled; let
   `ruff format` wrap long lines. Do not hand-wrap to satisfy a linter that
   is off.
5. **Blind `except Exception` is allowed at API/service boundaries.**
   `BLE001` is deliberately ignored (as the old gate's `B902` rule was):
   endpoints catch `Exception`, log it, and return a 500/503 response rather
   than crash the request. Do not narrow these to appease a linter; do narrow
   an `except Exception` that wraps a single clearly-bounded operation.
6. **Whitespace is handled by ruff** (W291/W293) and `ruff format`. There are
   no whitespace scripts; do not reintroduce them.

## Device behavior

- Intel BE200 (iwlwifi) firmware crashes when an interface scans while a
  monitor on the same radio is up (#314). Before an iwlwifi scan,
  `run_interface_scan` takes those monitors down and restores them after
  (`wlanpi_core/wpa/scan.py:519-618`). Keep that when you change a scan path.
- A scan uses `iw scan` on a monitor interface or with `detail=full`.
  Otherwise it uses `wpa_cli` when `wpa_cli status` reports a `wpa_state`,
  and falls back to `iw scan` (`wlanpi_core/wpa/scan.py:440-447,581-603`). It
  returns 409 when the same interface is already scanning, when a capture
  holds a monitor that an iwlwifi scan must pause, or when another iwlwifi
  scan runs in the same namespace (`wlanpi_core/wpa/scan.py:65-83,565-572`).
- In classic mode with automatic WLAN management, startup creates a
  `SystemManager`, which runs `sync_monitor_interfaces` to match monitor
  interfaces to their managed interfaces (`wlanpi_core/core/system.py:18-23`,
  `wlanpi_core/app.py:365-477`). `WLAN_MANAGEMENT=manual` and other modes skip
  it.
- Activating a namespaced network config deletes the configured interface,
  moves the phy into the namespace, and creates the interface again there.
  Monitors and other interfaces on that phy move with it
  (`wlanpi_core/services/network_namespace_service.py:923-986`). Look an
  interface up in its namespace, not only in the root one.
- The API allows 90 requests per minute by default (`wlanpi_core/core/rate_limit.py:32`),
  counted per device id for bearer callers and per client address otherwise;
  localhost HMAC callers and the WebUI's `wlanpi-webui` token from localhost
  are exempt.
  A tool that polls needs gaps between calls, or it gets 429.

## Writing tests

The test suite runs on Python 3.13 only (`tox -e py313`). It must be
deterministic and warning-clean. Hard rules, each one from a real failure:

1. **No wall-clock polling of mock state.** Never loop on `mock.called` with a
   deadline. Have the mock's `side_effect` set a `threading.Event` and wait on
   that event. Assert after synchronization, not after a sleep.
2. **Real threads need loud cleanup.** Any test that starts a monitor or
   background thread must stop it and wait for it to actually die before the
   test ends. Cleanup helpers must raise on timeout, never return silently: a
   leaked thread consumes the next test's mocks and fails an unrelated test.
3. **Patch where the code looks the name up.** If production does
   `from x import y` at module top, patch it at the consuming module, not at
   `x`. Lazy in-function imports are patched at the source module. Check the
   import style before writing the patch target.
4. **Shared mock sequences must be thread-safe.** A generator `side_effect`
   consumed by more than one thread corrupts silently. Use a lock plus index.
5. **Warning-clean or explicitly suppressed.** Tests that intentionally build
   invalid models (e.g. via `model_construct`) must scope-suppress the expected
   pydantic serializer warnings with `warnings.catch_warnings()` around the
   exact call. Never suppress globally; never leave expected warnings in the
   output, they bury real ones.
6. **No hardware or network access.** Tests run offline on CI runners. Anything
   touching wpa_supplicant, iw, dbus, or subprocesses is mocked. Hardware
   verification happens on a WLAN Pi, not in unit tests.
7. **Patching `x.time.sleep` patches stdlib `time` globally.** Modules that do
   plain `import time` all share the one `time` module object, so
   `patch("wlanpi_core.connection.monitor.time.sleep")` also no-ops the test's
   own `time.sleep` calls, turning polling loops into GIL-hogging busy-spins.
   Synchronize with `threading.Event.wait` (blocks in C, unaffected by the
   mock) instead of sleeping.
8. **Follow the matrix pattern.** Namespace scenarios live in
   `tests/scenarios/*.csv` with handlers in `tests/test_namespace_matrix/`.
   Add scenarios there rather than writing parallel one-off tests.

## OpenAPI docs

`docs/openapi.json` is generated (`scripts/export_openapi.py`) and maintained
by the sync workflow, which keeps a `chore: update generated OpenAPI
reference` PR open against `main`. Never hand-edit it; fix the source
docstrings or `openapi_docs.py`. PRs into `main` are gated on freshness (the
OpenAPI Reference Check workflow). If the check fails, regenerate and commit
the result in that PR. Placeholders like `<jwt>` in descriptions must sit
inside backticks or Swagger UI swallows them as HTML tags.

Regenerate with `tox -e openapi` (writes the file) or `tox -e openapicheck`
(fails on any diff, writes nothing) rather than running
`scripts/export_openapi.py` directly against whatever's in your venv.
`pyproject.toml`'s own dependencies are unpinned, so an ordinary install
pulls the newest fastapi/pydantic on PyPI; pydantic's JSON-schema output is
version-sensitive, so that can produce a `docs/openapi.json` that looks
right locally but still fails CI's diff against `requirements.txt`'s pinned
versions. Both tox envs install from `requirements.txt` to match CI exactly.

## Before you write

Reuse first, write second:

- Grep `wlanpi_core/utils/`, `core/`, `models/`, `schemas/`, and the existing
  services before adding a module, endpoint, or helper. This repo already paid
  for these.
- New endpoints go in the existing routers (`api/api_v1/endpoints/`).
- A dependency already installed (`requests`, `aiosqlite`, `psutil`,
  `sqlalchemy`, ...) covers most needs. Adding a new one needs a human OK.
  Leave `debian/changelog` unchanged.

## Cost and scope

- Smallest diff that fixes the issue. No speculative abstraction, no config for
  a value that never changes, no helper with one caller.
- Delete over add; boring over clever.
- No walrus operator (`:=`). Rewrite the assignment into a plain statement;
  readability beats the one-liner.
- Mark deliberate simplifications that cut a real corner (a global lock, an
  O(n²) scan, a naive heuristic) with a `# ponytail:` comment naming the
  ceiling and the upgrade path.
- Stop and ask the human before: creating a new top-level module or router
  file, or when the request could mean two changes with different API or
  device behavior. Don't spend 20 tool calls on a decision a human answers
  in one message.
- A fix that adds `null` to a response, runs more commands per request, or
  changes what a field means is a feature change. Ask first.
- Verify before committing: run the gates in "Tooling and gates"
  (`tox -e lint && tox -e formatcheck && tox`).

## Documentation

Write technical documentation using Diátaxis: tutorials teach, how-to guides
solve a task, reference documents the interface, and explanations provide
conceptual context. Choose one primary type per page.

Use clear, direct, task-oriented prose. Verify all technical statements against
the repository. Include prerequisites, exact commands or complete examples, and
a way to verify success where applicable. Do not invent behavior or duplicate
canonical reference material.

### House style

- Address the reader as "you."
- Use present tense and active voice.
- Start task pages with the goal and prerequisites.
- Use numbered steps for ordered actions and bullets for unordered facts.
- Put commands in fenced code blocks; put expected output immediately after.
- Use literal spelling for commands, paths, flags, config keys, and values.
- Use one canonical term for each concept.
- Never use emdashes; use commas or parentheses, or rewrite the sentence.
- Avoid filler such as "simply," "just," "obviously," and "easy."
- Warn immediately before destructive, privileged, costly, or production-impacting steps.
- Link to the canonical reference instead of duplicating option details.
