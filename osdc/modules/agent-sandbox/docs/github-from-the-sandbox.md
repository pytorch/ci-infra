# Reading GitHub from the sandbox

There is no `gh`, no `gh api` and no GitHub token in a task pod, and there will not be:
no credential inside the sandbox is the rule the whole design rests on, and a token in
the pod would be readable by whatever the agent runs. A task reads GitHub through the
**MCP gateway** instead. The gateway holds a read-only GitHub App's key, mints a token
limited to the task's granted repositories (cached per grant and replaced before it
expires), and forwards each call to
GitHub's official MCP server (`github/github-mcp-server` v2.3.0), which runs read-only.
Writes stay effects (`capabilities.effects`): proposed by the task, screened by the
dispatcher and applied outside the sandbox.

## Grant it in the manifest

```yaml
sandbox:
  harness: pi                    # or claude-code
  mcp_services:
    github:
      repos: [pytorch/pytorch]   # 1..16 repositories of one owner
      toolsets: [issues]         # within issues, pull_requests, repos
```

`toolsets` picks which tools the task sees: `issues` (issues and issue search),
`pull_requests` (pull requests, their files, diffs and reviews) and `repos` (files at a
ref, code and commit search). The repositories must have the GitHub App installed (today
`pytorch/pytorch`); a grant naming another fails the task before it runs, with GitHub's
reason. Public repositories outside the grant can still be read and searched: GitHub
allows that with any token.

## The tool names each harness sees

Both harnesses name a service's tools `mcp__github__<tool>`, for example
`mcp__github__issue_read`.

- **claude-code:** in `-p` mode a tool runs only if it is pre-approved, so list the ones
  the task needs: `--allowedTools mcp__github__issue_read,mcp__github__search_issues`.
- **pi:** the harness adds `mcp__github__*` to the allowlist; remove one with the
  manifest's `--exclude-tools mcp__github__search_issues`. `codemode` and `tool_search`
  are always off with a grant, so every call is a declared tool call.

## From `gh api` to MCP tools

| `gh api` | MCP tool | Arguments |
|---|---|---|
| `repos/{owner}/{repo}/issues/{n}` | `issue_read` | `method: get`, `owner`, `repo`, `issue_number` |
| `repos/{owner}/{repo}/issues/{n}/comments` | `issue_read` | `method: get_comments`, `owner`, `repo`, `issue_number`, `page`, `perPage` |
| `repos/{owner}/{repo}/issues/{n}/labels` | `issue_read` | `method: get_labels`, `owner`, `repo`, `issue_number` |
| `search/issues?q=...` | `search_issues` | `query` (natural language, not GitHub's `q` syntax), optional `owner` and `repo` to limit it to one repository, `sort`, `order`, `page` |
| `repos/{owner}/{repo}/issues?state=...` | `list_issues` | `owner`, `repo`, `state`, `labels`, `since` |
| `repos/{owner}/{repo}/pulls/{n}` | `pull_request_read` | `method: get`, `owner`, `repo`, `pullNumber` |
| `repos/{owner}/{repo}/pulls/{n}/files` | `pull_request_read` | `method: get_files`, `owner`, `repo`, `pullNumber`, `page`, `perPage` |
| `repos/{owner}/{repo}/pulls/{n}` with the diff media type | `pull_request_read` | `method: get_diff`, `owner`, `repo`, `pullNumber` |
| `repos/{owner}/{repo}/contents/{path}?ref=...` | `get_file_contents` | `owner`, `repo`, `path`, `ref` (`refs/heads/<branch>`, `refs/tags/<tag>`, `refs/pull/<n>/head`) or `sha` |

The first five need `toolsets: [issues]`, the pull-request rows `pull_requests`, and the
file row `repos`. Names and arguments are those of v2.3.0's README; check them again when
the pin in `kubernetes/base/github-mcp-server.yaml` moves.

## Adapting a skill or a prompt

A skill written for `gh` or for custom tools names tools the task no longer has. Tell the
model which MCP tool stands for each, in the skill or one line of the prompt. pytorch's
issue triage, for example, calls `get_issue`, `get_issue_comments` and `search_issues`:

> Use `mcp__github__issue_read` with `method: get` for `get_issue` and
> `method: get_comments` for `get_issue_comments`, and `mcp__github__search_issues` for
> `search_issues`.

## What is not available

- **Writes**: no tool that creates, edits, labels or comments exists in the task (the
  server is `--read-only`, the gateway asks for read-only, and the token cannot write).
  Use an effect.
- **Data only GraphQL exposes**, and anything the server has no tool for: the gateway does
  not pass raw REST or GraphQL calls through.
- **Unlimited calls**: a task stops at 300 calls (429 past it), because every task shares
  the App's hourly budget.
