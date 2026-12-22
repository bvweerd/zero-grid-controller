---
name: run-tests
description: Run the full test suite and provide a summary
---

# Run tests

1. `python -m pytest tests/ --tb=short`
2. Report how many tests passed, failed and were skipped; for failures only the FAILED/ERROR lines with context.
3. Suggest improvements for repeated failures.
