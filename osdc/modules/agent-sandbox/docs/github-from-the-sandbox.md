# Reading GitHub from the sandbox

There is no `gh`, no `gh api` and no GitHub token in a task pod, and there will not be:
no service credential inside the sandbox is the rule the whole design rests on, and a
token in the pod would be readable by whatever the agent runs. A task reads GitHub through
the **MCP gateway** instead, presenting only the grant the dispatcher signed for it, which
opens nothing but the gateway, only from the task's own pod. The gateway verifies it, holds
a read-only GitHub App's key, mints a token
limited to the task's granted repositories and to what its toolsets need (shared by tasks
granted the same, and replaced before it expires), and forwards each call to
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
      access: read               # optional: read is the default, and the only value for now
      exclude_tools: [search_issues]  # optional: tools the server must neither offer nor run
```

`toolsets` picks which tools the task sees: `issues` (issues and issue search),
`pull_requests` (pull requests, their files, diffs and reviews) and `repos` (files at a
ref, code and commit search). It also sets the token's permissions: metadata, plus issues,
pull requests or contents for each, at the grant's `access`. An `issues` grant's token
has no contents permission, for example, so even a wrong gateway rule could not read a
private repository's files with it. `access` is read until write access has a design of
its own (a server without `--read-only`, a limit on which manifests may grant it), so a
manifest that asks for `write` is refused. The repositories must have the GitHub App
installed (today `pytorch/pytorch` and `pytorch/ciforge`); a grant naming another stops the task before its
harness runs, with GitHub's reason in `errors.mcp`.

Every call must stay within the grant's repositories. GitHub lets any token read public
repositories, so the gateway checks each call itself: a tool call must name one of them with
`owner` and `repo`, and a `repo://` resource must be one of theirs. Searches follow from
that: `search_issues` and `search_pull_requests` are scoped by `owner` and `repo`, so their
query may not add `repo:`, `org:` or `user:`, and the other searches (`search_code`,
`search_repositories`, `search_commits`) ignore both and are refused, as are completions,
which the server answers for any repository. A refused call gets a
JSON-RPC error naming the reason, which the model can read and retry within the grant.

## The tool names each harness sees

Both harnesses name a service's tools `mcp__github__<tool>`, for example
`mcp__github__issue_read`.

- **claude-code:** in `-p` mode a tool runs only if it is pre-approved, so list the ones
  the task needs: `--allowedTools mcp__github__issue_read,mcp__github__search_issues`.
  The harness disallows Claude Code's MCP resource tools, which need no approval.
- **pi:** the harness adds `mcp__github__*` to the allowlist; remove one with the
  manifest's `--exclude-tools mcp__github__search_issues`. `codemode`, `tool_search` and
  the resource tools are always off with a grant, so every call is a declared tool call.

These lists shape what the model is offered; a task with a shell could call the gateway
with its grant itself. To make a tool unreachable, name it in the grant's `exclude_tools`:
the gateway sends it to the server on every call, so the server neither lists nor runs it.
It covers tools only: the `repos` toolset also serves files as `repo://` resources, which a
task with a shell can read through the gateway, so leave `repos` out to keep a task from
reading files. Names are checked only for their form, and one the server does not know (a
typo) excludes nothing: check `tools/list` after adding one.

## From `gh api` to MCP tools

| `gh api` | MCP tool | Arguments |
|---|---|---|
| `repos/{owner}/{repo}/issues/{n}` | `issue_read` | `method: get`, `owner`, `repo`, `issue_number` |
| `repos/{owner}/{repo}/issues/{n}/comments` | `issue_read` | `method: get_comments`, `owner`, `repo`, `issue_number`, `page`, `perPage` |
| `repos/{owner}/{repo}/issues/{n}/labels` | `issue_read` | `method: get_labels`, `owner`, `repo`, `issue_number` |
| `search/issues?q=...` | `search_issues` | `query` (natural language, not GitHub's `q` syntax, without `repo:`, `org:` or `user:`), `owner`, `repo`, `sort`, `order`, `page` |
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
> `method: get_comments` for `get_issue_comments`, and `mcp__github__search_issues` with
> `owner: pytorch`, `repo: pytorch` and a query in plain words for `search_issues`.

Map behavior, not only names. pytorch's `search_issues` always searches its own repository
for issues and drops the issue being triaged; the MCP tool needs `owner` and `repo` (the
gateway refuses a search without them), takes natural language rather than search syntax,
and can return the issue being triaged. pytorch's replay mode (`TRIAGE_REPLAY_ISSUE`, which hides
the triage bot's labels and comments) has no MCP equivalent. Say what the task needs in the
prompt, or filter after the run.

## What is not available

- **Writes**: no tool that creates, edits, labels or comments exists in the task (the
  server is `--read-only`, the gateway asks for read-only, and the token cannot write).
  Use an effect.
- **Data only GraphQL exposes**, and anything the server has no tool for: the gateway does
  not pass raw REST or GraphQL calls through.
- **Unlimited calls**: a task stops at 300 calls (429 past it), because every task shares
  the App's hourly budget. A batch of calls in one request is refused (400).
