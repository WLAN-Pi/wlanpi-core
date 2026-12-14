# Contributing

See the [WLAN Pi developer documentation](https://github.com/WLAN-Pi/developers) for contribution guidelines, workflow, branch naming, commit standards, and style guides.

## wlanpi-core Specific

### Pull Requests

Before submitting a PR:

1. Lint your code with `tox -e lint` and make sure it passes.
2. Format your code with `tox -e format`.
3. Create a test that validates your changes in `/tests`.
4. Ensure all tests pass by running `tox`.

These steps are run from the root of the repo. CI/CD will also run `tox` and fail if it does not pass.

PR scope and commits:

- Target `main`, the only long-lived branch, with one concern per PR (one domain router, one fix, or one refactor).
- Size is a soft target: above 500 changed lines, add a `Review order` section to the PR description; above 1,000 lines is acceptable when the change is cohesive. Split only at real seams, never to hit a number.
- Put file moves and formatting in separate commits from behavioral changes.
- Fix and feature PRs do not edit `debian/changelog` or `wlanpi_core/__version__.py` (see [WORKFLOW.md#versioning-and-releases](WORKFLOW.md#versioning-and-releases)).
- Keep code comments minimal and run [.agents/skills/no-comments/SKILL.md](.agents/skills/no-comments/SKILL.md) before committing.
- Full policy: [WLAN Pi PR size and scope guide](https://github.com/WLAN-Pi/developers/blob/main/CONTRIBUTING.md#pr-size-and-scope).

### Writing tests

The test suite runs on Python 3.13 (`tox -e py313`) and must stay deterministic and warning-clean. Each rule below comes from a real failure:

1. No wall-clock polling of mock state: never loop on `mock.called` with a deadline. Have the mock's `side_effect` set a `threading.Event` and wait on that event. Assert after synchronization, not after a sleep.
2. Real threads need loud cleanup: any test that starts a monitor or background thread must stop the thread and wait for the thread to exit before the test ends. Cleanup helpers must raise on timeout, never return silently, because a leaked thread consumes the next test's mocks and fails an unrelated test.
3. Patch where the code looks up the name: if production code does `from x import y` at module top, patch `y` at the consuming module, not at `x`. Patch lazy in-function imports at the source module. Check the import style before writing a patch target.
4. Shared mock sequences must be thread-safe: a generator `side_effect` consumed by more than one thread corrupts silently. Use a lock plus an index.
5. Warning-clean or explicitly suppressed: tests that intentionally build invalid models (for example via `model_construct`) must scope-suppress expected Pydantic serializer warnings with `warnings.catch_warnings()` around the exact call. Never suppress globally, and never leave expected warnings in output where they bury real ones.
6. No hardware or network access: tests run offline on CI runners. Mock calls touching `wpa_supplicant`, `iw`, `dbus`, or subprocesses. Run hardware verification on a WLAN Pi, not in unit tests.
7. Patching `x.time.sleep` patches stdlib `time` globally: modules using plain `import time` share one `time` module object. Calling `patch("wlanpi_core.connection.monitor.time.sleep")` also no-ops the test's own `time.sleep` calls and turns polling loops into `GIL`-hogging busy-spins. Synchronize with `threading.Event.wait` (blocks in C, unaffected by the mock) instead of sleeping.
8. Follow the matrix pattern: namespace scenarios live in `tests/scenarios/*.csv` with handlers in `tests/test_namespace_matrix/`. Add scenarios there rather than writing parallel one-off tests.

### Documentation style

Write technical documentation using Diátaxis: tutorials teach, how-to guides solve a task, reference documents the interface, and explanations provide conceptual context. Choose one primary type per page.

Use clear, direct, task-oriented prose verified against the repository. Include prerequisites, exact commands or complete examples, and a way to verify success where applicable. Do not invent behavior or duplicate canonical reference material.

House style:

- Address the reader as "you."
- Use present tense and active voice.
- Start task pages with the goal and prerequisites.
- Use numbered steps for ordered actions and bullets for unordered facts.
- Put commands in fenced code blocks; put expected output right after.
- Use literal spelling for commands, paths, flags, config keys, and values.
- Use one canonical term for each concept.
- Never use em dashes; use commas or parentheses, or rewrite the sentence.
- Avoid filler words such as "simply," "just," "obviously," and "easy."
- Warn right before destructive, privileged, costly, or production-impacting steps.
- Link to the canonical reference instead of duplicating option details.

### Code Review

1. All changes require at least one review.
2. Address any feedback from reviewers.
3. CI checks must pass.
4. Maintainers will handle the final merge.
