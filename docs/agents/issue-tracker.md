# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --json number,title,body,labels,comments`.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Make an issue a sub-issue of a parent**: use GitHub sub-issues (`gh issue create --parent ...` or `gh issue edit <parent> --add-sub-issue <child>` when supported). Otherwise, put `Part of #<parent>` at the top of the child body.
- **Blocking**: use GitHub's native issue dependencies where available (`gh issue create --blocked-by ...` or `gh issue edit <child> --add-blocked-by <blocker>`). Otherwise, put `Blocked by: #<n>` at the top of the issue. A ticket is unblocked when every blocker is closed.
- **Comment**: `gh issue comment <number> --body "..."`.
- **Apply/remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`.
- **Close**: explain the resolution in a comment, then run `gh issue close <number>`.

Infer the repo from `git remote -v`; run `gh` from this repository. File issues only in the user's repository. Before the first issue creation in a session, verify the target with `gh repo view --json nameWithOwner`.

## Pull requests as a triage surface

**PRs as a request surface: no.** Keep external PRs out of the issue-triage queue unless this is deliberately changed later.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Read it with `gh issue view <number>`.
