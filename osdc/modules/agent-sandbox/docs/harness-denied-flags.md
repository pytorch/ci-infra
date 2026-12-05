# Why some harness flags are refused

Callers pass their own harness flags (`harness_args`). We let almost all of them
through, but refuse a short list per harness (`DENIED_FLAGS` in `dispatcher/harness.py`)
that makes no sense in the sandbox. Only `claude-code` takes flags today; a new harness
gets its own list. This list catches mistakes. What a task must not do is up to its
manifest (below).

## claude-code

| Flag | Why it is refused |
|------|-------------------|
| `--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions`, `--permission-mode bypassPermissions` | Turns off the allow and deny rules, so Claude can use every tool, shell included. |
| `--permission-mode auto` | A model approves each tool call, shell included, instead of the allow rules. `manual`, `plan`, `dontAsk` and `acceptEdits` are allowed. |
| `--settings` | Settings can add hooks (shell commands Claude runs) and change the permission mode. |
| `--setting-sources` | The sandbox sets `user` so the PR's own `.claude/` settings, `CLAUDE.md` and `.mcp.json` are not loaded. This flag would undo that. |
| `--mcp-config` | An MCP server is a program Claude starts. |
| `--plugin-dir`, `--plugin-url` | Plugins can bring hooks and MCP servers; `--plugin-url` downloads one. |
| `--remote-control` | Hands the session to something outside the sandbox. |
| `--agents`, `--agent` | An agent definition can set its own permission mode, hooks and MCP servers, and this list does not look inside it. pytorch's review uses the built-in `Agent` tool, which needs neither; refused until a caller needs custom agents. |
| `--model`, `--fallback-model` | The manifest picks the model. |
| `-p`, `--print`, `--output-format`, `--input-format` | The sandbox sets these. Reading the result (`execution.json`, `structured_output.json`) depends on them. |

A flag is refused in both forms, `--flag value` and `--flag=value`, with HTTP 403.

Allowed on purpose: `--tools`, `--allowedTools`, `--disallowedTools`, `--max-turns`,
`--effort`, `--add-dir`, `--append-system-prompt`, `--json-schema`,
`--strict-mcp-config`.

The names were checked against `claude --help` for the version the task image pins
(2.1.280). Check them again when that version changes.

## Arguments the manifest sets

A manifest can set harness arguments of its own (`sandbox.harness_args`). They go before
the caller's and follow the same rules. The caller cannot undo a deny: Claude Code adds up
every `--disallowedTools`, and a denied tool stays denied whatever `--allowedTools` or
`--tools` say.

Shell is not on the list above, so a caller could allow it. A shell can reach every
repository git-proxy serves, private ones included (README, Limitations). Until git-proxy
checks who is asking, a claude-code manifest should deny it:

```yaml
sandbox:
  harness: claude-code
  harness_args: [--disallowedTools, Bash]
```
