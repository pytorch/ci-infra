# Why some harness flags are refused

Callers pass their own harness flags (`harness_args`). We let almost all of them
through, but refuse a short list per harness (`DENIED_FLAGS` in `dispatcher/harness.py`)
that makes no sense in the sandbox. `claude-code` and `pi` take flags; a new harness gets
its own list. This list catches mistakes. What a task must not do is up to its manifest
(below).

## claude-code

| Flag | Why it is refused |
|------|-------------------|
| `--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions`, `--permission-mode bypassPermissions` | Turns off the allow and deny rules, so Claude can use every tool, shell included. |
| `--permission-mode auto` | A model approves each tool call, shell included, instead of the allow rules. `manual`, `plan`, `dontAsk` and `acceptEdits` are allowed. |
| `--settings` | Settings can add hooks (shell commands Claude runs) and change the permission mode. |
| `--setting-sources` | The sandbox sets `user` so the PR's own `.claude/` settings, `CLAUDE.md` and `.mcp.json` are not loaded. This flag would undo that. |
| `--mcp-config`, `--strict-mcp-config` | An MCP server is a program Claude starts. MCP services come only from the manifest's `mcp_services`, for which the harness sets both, pointing at the gateway. |
| `--plugin-dir`, `--plugin-url` | Plugins can bring hooks and MCP servers; `--plugin-url` downloads one. |
| `--remote-control` | Hands the session to something outside the sandbox. |
| `--agents`, `--agent` | An agent definition can set its own permission mode, hooks and MCP servers, and this list does not look inside it. pytorch's review uses the built-in `Agent` tool, which needs neither; refused until a caller needs custom agents. |
| `--model`, `--fallback-model` | The manifest picks the model. |
| `-p`, `--print`, `--output-format`, `--input-format` | The sandbox sets these. Reading the result (`execution.json`, `structured_output.json`) depends on them. |
| `--system-prompt` | Replaces Claude's default prompt with the caller's text, and a manifest's `--append-system-prompt` would sit next to it. A manifest that needs its own prompt uses `--system-prompt-file` (below). |

A flag is refused in both forms, `--flag value` and `--flag=value`, with HTTP 403.

`--system-prompt-file` and `--append-system-prompt-file` read the file they name into
Claude's system prompt, so they take only a path under `/home/sandbox`, where the
manifest's trusted files from the default branch land: a file from the checkout or the
input files there would put text from the pull request where the trusted rules go. The
text form `--append-system-prompt` is not a file and is allowed. Under a manifest with
`trusted_checkout: true`, these flags, pi's `-e`, `--extension` and `--skill`, and the path
form of pi's `--result-schema` may not name anything in `/home/sandbox/trusted`: that holds
every file of the default branch, not only the ones the manifest chose to load.

Allowed on purpose: `--tools`, `--allowedTools`, `--disallowedTools`, `--max-turns`,
`--effort`, `--add-dir`, `--append-system-prompt`, `--json-schema`.

The names were checked against `claude --help` for the version the task image pins
(2.1.280). Check them again when that version changes.

## pi

| Flag | Why it is refused |
|------|-------------------|
| `--provider`, `--model`, `--models`, `--api-key`, `--list-models` | The manifest picks the model, and pi reaches it only through the sigv4 proxy. |
| `--mode`, `--print`, `-p`, `--export` | The sandbox sets the mode; reading the result depends on pi's JSON events. |
| `--continue`, `-c`, `--resume`, `-r`, `--session`, `--session-id`, `--fork`, `--session-dir` | Every task starts a new session that is not saved (`--no-session`). |
| `--agent-dir` | pi's config directory is the harness's own; another one could add settings, models or a provider elsewhere. |
| `--approve`, `-a` | Trusts the project's own `.pi/` files, which `--no-approve` keeps out. |
| `--prompt-template`, `--theme` | Load files the harness did not name. |
| `--system-prompt` | pi reads a file when the value names one, so it could put a checkout or input file into pi's instructions. |

Three more rules for pi:

- `-e`/`--extension` and `--skill` load code and instructions, so they take only a path
  under `/home/sandbox`, where the manifest's trusted files from the default branch land:
  not the checkout, not the input files, not `builtin:<name>`, nothing with `..`.
- An argument starting with `@` is refused: pi attaches that file to the prompt. One with
  `@` further in (a JSON value, say) is fine.
- A bare `--` is refused: pi reads everything after it as the prompt.

Allowed on purpose: `--thinking`, `--tools`/`-t`, `--exclude-tools`/`-xt` (the harness
turns them into one allowlist; README, *Agent harnesses*), the harness's own
`--result-schema`, and the flags that only narrow, such as `--no-tools`.

Rewritten, not refused: `--append-system-prompt`. pi would read a file when the value
names one, so the harness takes the flag out, writes every value to a file of its own (in
order, joined by a blank line, as pi joins repeated ones) and passes pi that path: the value
is always text, whatever it says. The values all come from one side: a caller may not add
one to a manifest's (below).

No caller flag names an MCP config or turns MCP on: the harness passes `--no-mcp` unless the
manifest grants `mcp_services`, and then loads pi's built-in MCP with `-e builtin:mcp`
(`--no-extensions` turns it off; a caller's `-e` and `--extension` take only a path under `/home/sandbox`, so never
`builtin:mcp`) and writes
the only `mcp.json` pi reads (in its agent dir, which `--agent-dir`, refused, would
replace). A caller's `--no-mcp` only turns MCP
off. `codemode`, `tool_search` and the MCP resource tools are excluded whenever MCP is on.

The names were checked against `pi --help` for the version the task image pins (1.8.0).
Check them again when that version changes.

## Arguments the manifest sets

A manifest can set harness arguments of its own (`sandbox.harness_args`). They go before
the caller's and follow the same rules. The caller cannot undo a deny: Claude Code adds up
every `--disallowedTools`, and a denied tool stays denied whatever `--allowedTools` or
`--tools` say; the pi harness keeps every `--exclude-tools` and passes them all to pi,
which applies them after `--tools`.

Nor can the caller replace a manifest's choice. For most flags that take one value, the
last one wins, so a caller's value after the manifest's would silently replace it: a
manifest's `--tools ""` would become the caller's `--tools bash`. Claude Code's `--tools`
adds up instead, so a caller's would widen the manifest's list. The dispatcher refuses such a request
with 403 instead (`SINGLE_VALUE_FLAGS` in `dispatcher/harness.py`): pi's `--tools`/`-t`,
`--append-system-prompt`, `--result-schema` and `--thinking`; Claude Code's `--tools`,
`--append-system-prompt`, `--json-schema`, `--max-turns`, `--effort` and
`--permission-mode`. A caller sets these only when the manifest leaves them open. The list
covers the flags it names, no others: check it with the deny-lists above whenever the pinned
`claude` or `pi` version changes, since a one-value flag missing from it can still be
overridden by a caller.

Every other flag reaches the harness unchanged, after the manifest's, and the harness's own
parser decides what a repeat means: for a flag that takes one value the last one wins, a
list flag keeps every value. Most only narrow, are cosmetic, or fail the caller's own run.
Two widen and are allowed on purpose: Claude Code's `--allowedTools` and `--add-dir` add
up, so a manifest limits with denies (`--disallowedTools`, `--exclude-tools`), never with
`--allowedTools`. Two gaps, with no effect today: Claude Code's
`--max-budget-usd` takes one value but is not in `SINGLE_VALUE_FLAGS`, so a caller's would
replace a manifest's (no manifest sets it); and its session flags (`--continue`,
`--resume`, `--session-id`, `--fork-session`) are not refused as pi's are, which does
nothing in a fresh pod.

Shell is not on the list above, so a caller could allow it. A shell can reach every
repository git-proxy serves, private ones included (README, Limitations). Until git-proxy
checks who is asking, a manifest should deny it:

```yaml
sandbox:
  harness: claude-code
  harness_args: [--disallowedTools, Bash]
```

```yaml
sandbox:
  harness: pi
  harness_args: [--exclude-tools, bash]
```
