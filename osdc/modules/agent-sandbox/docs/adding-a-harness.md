# Adding an agent harness

A harness is the program that runs a task's agent in the task pod: `claude-code` and `pi`
today, beside the built-in loop. A manifest picks one with `sandbox.harness`, and callers
pass the harness's own flags in `harness_args`. This guide lists every step to add one,
with the file to change and the rule each step keeps. The two existing harnesses are the
worked examples: `agent/claude_harness.py` and `agent/pi_harness.py`, which share
the result limits and the deadline stop in `agent/harness_common.py`.

The rules all come from one contract: the pod holds no credential, nothing in the checkout
or the input files configures the harness, the manifest's arguments go first and a caller
cannot undo them, and the run comes back in the same shape whatever the harness.

## 1. Accept the name

`dispatcher/manifest.py`: add the name to `HARNESSES`. A manifest naming anything else is
refused. Tests in `dispatcher/test_manifest.py`: a manifest with the harness loads, with and
without `harness_args`.

Accept the name only once the task image can run it (steps 3 and 4 land first):
`agent/sandbox.py` runs the built-in loop for any harness it does not know.

## 2. Refuse the flags that would undo the sandbox

`dispatcher/harness.py`:

- `DENIED_FLAGS[<harness>]`: flags refused whatever their value. Go through the binary's
  `--help` for the pinned version and refuse every flag that picks the model or provider,
  passes a key, changes the output mode the harness reads, resumes or saves a session,
  points at another config directory, trusts the project's own files, or loads settings,
  plugins, servers or prompts from a path the harness did not name.
- `DENIED_VALUES[<harness>]`: flags refused only with some values (claude-code's
  `--permission-mode auto`).
- `TRUSTED_PATH_FLAGS[<harness>]`: flags that load a file (pi's `-e` and `--skill`),
  accepted only with a path under `/home/sandbox`, where the manifest's trusted files land.
- `ATTACHING_HARNESSES`: add the harness if it reads an argument starting with `@` as a
  file, or everything after a bare `--` as the prompt; both are then refused.

The same checks run on the manifest's `harness_args` (as a `ManifestError`) and the
caller's (HTTP 403). Add a section to `docs/harness-denied-flags.md` with the reason for
each flag and the version whose `--help` you checked. Tests in `dispatcher/test_harness.py`:
one parametrized test over the list in both `--flag value` and `--flag=value` forms.

## 3. Pin the binary in the task image

`agent/Dockerfile`: an exact version, fetched with its checksum (`ADD --checksum`, as Claude
Code is) or installed from a committed lockfile with integrity hashes and no install
scripts (as pi is, `npm ci --ignore-scripts` from `agent/pi/`). Pin its runtime and any
helper binaries the same way, with a comment saying where each pin comes from. Files copied
from elsewhere (pytorch's pi-agent, say) go in their own directory with a `SOURCE.md`
naming the commit.

`deploy.sh` tags the image with a hash of every file in `agent/` but tests, so a lockfile or
a copied file changing rebuilds it. Check the build: `docker build --platform linux/amd64`
in `agent/`, then run the binary's `--version` in the image.

## 4. Write the harness module

`agent/<name>_harness.py` with `run(task, args, model, time_limit_s, task_path=None, mcp_services=(), mcp_token="")
-> dict`, and one line in `agent/sandbox.py`'s harness table so `run_task` calls it. Copy it
into the image in `agent/Dockerfile`. It must:

- **Take a task file as a file**: with `task_path` (a `/run` `task_file`), the prompt is
  that file and can be larger than one command-line argument may be. Pass it the way the
  binary reads a file or stdin (Claude Code on stdin, pi as an attached `@file`), never on
  the command line.

- **Start outside the checkout**, from an empty directory or `/workspace`, so the
  checkout's own config files are not the working directory's (claude-code runs from
  `/workspace/run`, pi from `/workspace`).
- **Load nothing from the checkout or the input files**: every discovery switch off
  (`--setting-sources user`; pi's `--no-extensions --no-skills --no-context-files --no-mcp
  ...`), with a test that plants the harness's config files in the checkout.
- **Keep the task out of argv as a flag**: end options with `--` before the task, or attach
  it from a file the harness writes, with tests for a task like `--approve`.
- **Reach the model only through sigv4-proxy**, with no real credential: point the
  harness's Bedrock endpoint at `http://$SIGV4_PROXY` and turn its own signing off or give
  it placeholder keys. Drop any inherited `AWS_*` variable.
- **Make no other network calls**: telemetry, update checks and nonessential traffic off.
- **Use the manifest's model and nothing else.** If the harness falls back to another model
  when it does not know one (pi does), check first and fail the task (pi's
  `model_known`, with `pi --list-models`).
- **Close stdin** unless the harness reads the task from it. pi waits on an open stdin.
- **Stop at the deadline**: start it in its own session and stop the whole process group
  (`harness_common.wait_or_stop`).
- **Never raise for a failed run.** Return `errors.harness` for a non-zero exit, a failed
  model call (pi exits 0 on one), a refused tool and the deadline; raise `OSError` only when
  the binary cannot start, which `sandbox.py` reports.
- **Return the same shape**: `report` (the final text, cut with
  `harness_common.bounded_report`), `harness` (exit code, turns, tokens, cost),
  `outputs/execution.json` in claude-code-base-action's shape (a JSON array of the run's
  messages ending in a result), and, when the caller asks for one, a schema-checked
  `outputs/structured_output.json` and `structured_output` (claude-code's `--json-schema`,
  pi's `--result-schema`). The action turns these into `execution_file` and
  `structured_output`, so callers can swap harnesses without changing later steps.
- **Let a manifest restrict tools so a caller cannot undo it**: make sure the harness's
  own flags add exclusions up (Claude Code's `--disallowedTools`), or take every tool flag
  out of the args and pass the harness one computed allowlist and one exclusion list (pi),
  before the manifest's and caller's args, where a trailing value flag or `--` cannot
  hide them. List the harness's flags that take one value in `SINGLE_VALUE_FLAGS`
  (`dispatcher/harness.py`), so a caller cannot replace a value the manifest sets.
- **Give the task exactly its granted MCP services**, if the binary speaks MCP: with
  `mcp_services` (from `SANDBOX_MCP_SERVICES`), write a config naming one http server per
  service at `harness_common.mcp_url(service)`, with `harness_common.mcp_headers(token)`
  (the task's signed grant, `SANDBOX_MCP_TOKEN`) as its only header, outside the
  checkout, and make it the only config the binary reads (claude-code's `--mcp-config`
  with `--strict-mcp-config`; pi's `mcp.json` in its agent dir, with `direct` exposure so
  its allowlist applies); without, configure none. Then add the harness to
  `MCP_HARNESSES` in `dispatcher/manifest.py`, which refuses a grant for any other, and
  refuse the flags that would add a server or replace the harness's config (claude-code's
  `--mcp-config` and `--strict-mcp-config`).

Tests in `agent/test_<name>_harness.py` against a fake binary that records its argv, cwd,
env and stdin and prints events, as `test_claude_harness.py` and `test_pi_harness.py` do.

## 5. Allow the model in IAM, if it is a new family

The sigv4-proxy role (`terraform/main.tf`) allows only the inference-profile families it
lists. A harness that needs another family (an OpenAI model, say) needs it added there,
with direct foundation-model invocation still denied. If the harness's own model catalog
lacks the model and it runs offline, give it the model's definition in the config the
harness writes (README, *Choosing the Bedrock model*, *Adding a model*).

## 6. Prove it on staging

Add `kubernetes/base/capabilities/osdc-integration-test-<name>.yaml` (the canary client,
`harness: <name>`, shell denied) and list it in `kubernetes/base/kustomization.yaml`;
`dispatcher/test_manifest.py` fails until it is listed. Add a `test-agent-sandbox-<name>`
job beside `test-agent-sandbox-claude` and `test-agent-sandbox-pi`, inside the
`AGENT_SANDBOX` block of `osdc/integration-tests/workflows/integration-test.yaml.tpl`, and
to `AGENT_SANDBOX_JOBS` in `osdc/integration-tests/scripts/python/test_run.py`. Its step
runs one task through the action and fails unless the harness read the checkout (a
successful read under the checkout in `execution_file`) and returned a structured output.
The merge queue runs it on meta-staging-aws-ue1.

## 7. Document it

README, *Agent harnesses*: the command the harness runs, its environment, how its tool
policy works and how a manifest denies shell, its outputs, and a link to its section in
`docs/harness-denied-flags.md`. README, *Integration test*: the new step.
