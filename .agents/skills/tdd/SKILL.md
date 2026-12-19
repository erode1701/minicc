---
name: tdd
description: >-
  Apply test-driven development for bug fixes and focused changes when a cheap,
  clear local test path exists: write the failing regression test first, verify
  it fails for the right reason, implement the minimal fix, and verify it
  passes.
---

# TDD Bug Fix

When fixing a bug with a clear, cheap test path, make the broken behavior
executable before changing production code. The goal is a focused regression
test that fails before the fix and passes after it.

Do not force a test when it would be impractical. If the available test would
require broad harness setup, brittle mocks, slow end-to-end infrastructure, or
large unrelated fixture churn, skip adding a new test and use the closest
useful verification instead.

## Workflow

1. **Understand the bug.** Identify the intended behavior, current behavior,
   affected path, and smallest observable reproduction.
2. **Choose the narrowest executable check.** Prefer the closest unit,
   component, integration, or regression test already used for that codepath.
3. **Write the failing test first.** Add the smallest focused test that would
   have caught the bug. Encode intended behavior, not implementation details.
4. **Run the new test before fixing.** Confirm it fails for the intended
   reason. If it passes or fails for an unrelated reason, fix the test or
   reproduction first.
5. **Fix the bug.** Make the smallest production change that satisfies the
   intended behavior while preserving nearby contracts.
6. **Rerun the regression test.** Confirm the test now passes.

## Guardrails

- Do not change tests merely to match a wrong implementation.
- Do not weaken existing assertions unless the expected behavior has genuinely
  changed and the reason is clear.
- Keep the regression test focused on the bug. Avoid broad fixture churn.
- Prefer no new test over a bad test that tests mocks or mirrors implementation.

## Final Response

Report the evidence:
- The failing-before test/check and failure produced.
- The passing-after test run and any nearby validation performed.
- If failing-before evidence could not be demonstrated, state why.
