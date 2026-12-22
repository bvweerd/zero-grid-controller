---
name: fix-issue
description: Fetch a GitHub issue, analyze it, fix it, and open a PR
---

# Fix issue #<number>

1. `gh issue view <number> --json title,body,labels,comments`
2. Find the cause; fix it with a test that fails without the fix.
3. Run the checks in CLAUDE.md.
4. Commit as `fix: resolves #<number> - <short description>`.
5. `gh pr create --base dev --title "fix: #<number> <title>" --body "Fixes #<number>"`
