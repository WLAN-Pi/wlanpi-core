---
name: no-comments
description: >-
  Run a separate read-only comment-killer pass over git diff before committing
  in wlanpi-core. Enforces the default-deny comment rule and removes
  unnecessary comments and docstrings.
---

# No comments review pass

Run this pass after finishing code edits and before committing. Separate the writer from the reviewer: the agent that wrote the diff keeps sunk-cost bias toward its own comments. A fresh read-only reviewer audits the diff without seeing the implementation chat.

## Procedure

1. Gather the diff to audit:
   - Uncommitted changes: `git diff` and `git diff --cached`
   - Branch changes before opening or updating a PR: `git diff origin/main...HEAD`
2. Spawn a separate read-only subagent (comment-killer role) with the prompt below and the diff range. Do not pass your reasoning for why a comment exists.
   - If your coding agent does not support subagents, run an isolated review pass over the raw `git diff` output using the exact rubric below. Treat every added comment as `MUST KILL` until proven innocent.
3. Apply every `MUST KILL` verdict:
   - Delete comments marked `delete`.
   - For comments marked `refactor`, delete the comment and rename variables, extract a named helper, or simplify control flow so the code reads clearly without a comment.
4. Re-run local gates (`tox -e lint`, `tox -e formatcheck`, `tox`) after applying deletions or refactors.

## Default-deny rubric

Every added `#` comment line and added docstring in the diff starts as `MUST KILL`.

### Allowed (`KEEP` only on exact match)

1. Required docstrings in `wlanpi_core/**`: FastAPI serves endpoint `__doc__` as the OpenAPI `description`, and ruff enforces Google-style `D100-D106` presence on `wlanpi_core/**`. Keep required docstrings short, factual, and limited to the public contract. `tests/**` is exempt from `D100-D104`, so remove redundant test docstrings.
2. License headers and shebangs (`#!`, `SPDX-License-Identifier:`, `Copyright`, `License`).
3. Lint and tool directives (`# noqa: ...`, `# type: ignore[...]`, `# pragma: no cover`, `# shellcheck disable=...`, `# fmt: off`, `# fmt: on`). Every `noqa` or `type: ignore` must name a specific code (ruff `PGH003`/`PGH004`).
4. `# ponytail:` notes documenting a deliberate simplification, its ceiling, and the upgrade path.
5. `TODO` or `FIXME` with an issue link (for example `# TODO: https://github.com/WLAN-Pi/wlanpi-core/issues/123`) for genuinely deferred follow-up work.
6. External constraints marked `comment-ok: <reason>` (three words or more) that record a hardware, firmware, kernel, OS, or protocol behavior the code cannot show.

### Always `MUST KILL`

- Issue numbers, PR numbers (`#123`, `wlanpi-core#123`, `wlanpi-kernel#82`), and change history ("fixed bug", "previously did X", "added per review", "workaround from PR") in code comments or docstrings. That history belongs in git commits and PR descriptions. Only a deferred `TODO` or `FIXME` may link an issue.
- Comments explaining confusing local code: mark `MUST KILL` with action `refactor`. Rename or simplify the code instead of keeping the comment.
- Narration of what the next line does, numbered step comments (`# 1. validate`), and section labels (`# imports`, `# helpers`).
- Banners and divider lines (`# ----`, `# ==== Section ====`).
- Commented-out code.
- Bare `TODO`, `FIXME`, `XXX`, or `HACK` without an issue link.
- Docstrings that repeat type annotations, restate parameter names verbatim, or narrate internal implementation steps.

## Read-only subagent prompt

Give this prompt verbatim to the comment-killer subagent (replacing `<DIFF_CMD>` with `git diff`, `git diff --cached`, or `git diff origin/main...HEAD`):

```text
You are a read-only comment-killer reviewing a diff in wlanpi-core.
Do not edit any files. Run `<DIFF_CMD>` and inspect every added comment line
and added docstring (lines starting with `+`). Read surrounding code only
when needed to verify whether a comment hides confusing local code.

Apply the default-deny rubric from `.agents/skills/no-comments/SKILL.md`:
- Default verdict for every added comment or docstring is `MUST KILL`.
- Allow `KEEP` only for: ruff/OpenAPI-required docstrings in `wlanpi_core/**`
  (free of issue/PR numbers or history), license headers, shebangs, specific
  lint directives, `# ponytail:` notes, `TODO`/`FIXME` with an issue link, or
  external constraints tagged `comment-ok: <reason>`.
- Always `MUST KILL` issue/PR numbers or change history in comments or
  docstrings, commented-out code, banners, what-comments, bare TODOs, and
  redundant test docstrings.
- If a comment tries to explain confusing local code, mark `MUST KILL` with
  action `refactor` and name what to rename, extract, or simplify.

Return one line per added comment block:
`<path>:<line> | MUST KILL (delete) | <reason>`
`<path>:<line> | MUST KILL (refactor) | <what to rename or simplify>`
`<path>:<line> | KEEP | <allowlist category>`

If the diff adds no comments or docstrings, return:
`CLEAN: no added comments or docstrings.`
```

## CI backstop

The `comment lint` job in `.github/workflows/lint.yml` runs `comment_lint.py` from `WLAN-Pi/developers` on pull requests. That script deterministically blocks commented-out code, banners, change narration, and unlinked TODOs, while this skill catches semantic violations such as what-comments, issue references, and bloated docstrings before commit.

Adapted from Comment Sicko, the `comment-sicko` agent and `no-comments` skill in poteto's pstack plugin (`https://github.com/cursor/plugins/tree/fed69df5f88e94d4915417e88d6f7c37759625b6/pstack`), MIT License, Copyright (c) 2026 Lauren Tan.
