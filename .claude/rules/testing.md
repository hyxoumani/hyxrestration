---
paths:
  - "**/*test*"
  - "**/*spec*"
  - "**/tests/**"
---

# Testing Conventions

- Test names describe behavior, not implementation ("rejects_invalid_move" not "test_func_3")
- One assertion per test when practical
- New code paths require tests before merging
- Flaky tests: run 3x, pass 2/3 = flaky (flag it, don't fail the suite), 0/3 = real failure
- Test failures block session completion via the test-gate hook
- Regression tests must fail without the fix and pass with it
- Change a module constant in a test with `monkeypatch.setattr`/`setitem`, never
  assign-and-restore a literal: `test_qa_batch_runs.py` restored the sweep budget to
  the 10.5 of its own day and ran 111 days of later tests against it (mistakes #271)
