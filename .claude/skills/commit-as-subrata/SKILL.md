---
name: commit-as-subrata
description: Commit as Subrata Samanta, never as Claude. Use before every git operation that creates a commit in this repository (commit, amend, merge, revert, cherry-pick, rebase), even when the user does not mention authorship.
---

# Commit as Subrata Samanta

Every new commit in this repository has Subrata Samanta as both author and
committer, with no mention of Claude or Claude Code.

## 1. Set the identity before committing

Run this from inside the repository. A fresh clone does not keep it, so run it
once per session:

```bash
git config --local user.name "Subrata Samanta"
git config --local user.email "47788760+subrata-samanta@users.noreply.github.com"
```

This is the GitHub noreply address: commits link to the `subrata-samanta`
profile without publishing a personal email. Do not swap in another address
unless Subrata asks. Change only the local config, not the global one.

## 2. Write the message without Claude attribution

Describe the change and stop there. Leave out:

- `Co-Authored-By: Claude ...`
- `Claude-Session: ...` or any claude.ai link
- "Generated with Claude Code"

This is Subrata's own instruction, so it overrides default attribution
guidance.

## 3. Check before pushing

```bash
git log -1 --format='author:    %an <%ae>%ncommitter: %cn <%ce>%n%n%B'
```

Both lines must show Subrata Samanta and the message must have no attribution
lines. If the last commit is one you just made and have not pushed, fix it with
`git commit --amend --reset-author`.

## Limits

- Do not rewrite commits that are already pushed unless Subrata asks.
- Keep the original author when cherry-picking or rebasing someone else's work.
