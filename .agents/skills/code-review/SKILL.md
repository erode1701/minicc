---
name: code-review
description: >-
  Review code changes, branches, or pull requests for correctness, security,
  lifecycle bugs, scope discipline, and test strength. Project-agnostic: reads
  the target repository's own AGENTS.md / GEMINI.md / CLAUDE.md and docs/rules
  before judging the diff.
---

# Code Review

Review changes for real defects—**not** trivial style preferences. One
evidence-backed blocking bug is worth more than ten nitpicks.

## Step 1: Establish Baseline & Load Repo Rules

1. Determine the exact diff baseline (`git status` and `git diff <base>...HEAD`
   or staged/working-tree diff). Read enough surrounding context to understand
   intent.
2. Read the repository's own conventions first (whatever exists):
   - `AGENTS.md`, `GEMINI.md`, or `CLAUDE.md`
   - `docs/architecture.md`, `docs/rules/`, or equivalent local guidelines
   - Relevant design docs / decision records
   Do not judge repo-specific rules from memory.

## Step 2: What to Look For (Prioritized)

1. **Correctness & contracts:** Edge cases, off-by-one errors, null/empty
   handling, mismatched caller/callee assumptions, broken error codes or
   cancellation paths.
2. **Error handling:** Swallowed exceptions, cleanup errors masking primary
   errors, unvalidated `catch-and-continue`.
3. **Concurrency & resource lifecycle:** Race conditions, leaked handles or
   subprocesses, non-quiescent shutdown, fragile `sleep`-based synchronization.
4. **Security & boundaries:** Auth/permission bypasses, path traversal, command
   or SQL injection, leaked secrets/credentials, personal data in commits.
5. **State & recovery:** Non-idempotent retries, side-effect replay, derived
   caches diverging from the source of truth.
6. **Scope & simplicity:** Unnecessary abstractions, dead code, speculative
   branches, unrelated refactors, duplicated logic.
7. **Tests & evidence:** Verify tests actually fail when the target regression
   occurs (not mirroring implementation details). Security/validation changes
   should include negative-control tests.
8. **Doc & code sync:** Public behavior, config, schema, or interface changes
   should update matching docs. Avoid metaphor-heavy filler or stale comments.

## Step 3: Output Format

Classify each finding as:
- **Blocker:** Must fix before merge (bug, security issue, broken contract,
  missing verification).
- **Suggestion:** Concrete improvement worth considering.

For every finding, state:
1. **Location** (`file:line`)
2. **Defect & impact**
3. **Evidence / failure scenario**
4. **Minimal fix direction**

Do not repeat mechanical checks that already passed (linters, formatters, or
passing test gates). If no meaningful issues are found, say so plainly.
