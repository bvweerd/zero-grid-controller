---
name: review-pr
description: Thoroughly review a pull request
---

# Review PR <number>

1. `gh pr view <number> --json title,body,files,reviews` and `gh pr diff <number>`
2. Check correctness, edge cases in the control loop, the invariants and conventions in CLAUDE.md, tests for the change, and breaking changes to the config entry, subentries or unique IDs.
3. Write the findings as a markdown list and post them: `gh pr review <number> --comment --body "[your review]"`
