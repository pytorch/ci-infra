# pi, as pytorch runs it

Copied unchanged from pytorch/pytorch `.github/actions/pi-agent/` at
`649ef464a7bc62efdde23b3edc25208c78803e58` (main, 2026-12-11), which pins
`@earendil-works/pi-coding-agent` 1.8.0 (pytorch/pytorch#208993).

- `package.json`, `package-lock.json`: the pi install. `agent/Dockerfile` runs
  `npm ci --ignore-scripts` against them into `/opt/pi`.
- `submit-result.ts` (pytorch's `extensions/submit-result.ts`): the pi extension that adds
  the `submit_result` tool for `--result-schema`, validating the model's answer against the
  schema.

To move pi, take `package.json`, `package-lock.json` and `submit-result.ts` from the same
newer pytorch commit and update the commit above. Move them together: `submit-result.ts`
uses pi's extension API (`registerTool`, the `agent_before_settle` event), which can change
with pi. Without a pytorch commit to take them from, run
`npm install --package-lock-only --ignore-scripts` with the new version and check on the
built image that `--result-schema` still returns a structured output.

## The execution file

pytorch's pi-agent also has `claude-execution.jq`, which turns pi's event stream into
claude-code-action's execution-file shape. It is not copied: `pi_harness.execution_messages`
is a field-for-field Python port of it at the commit above. pytorch's action is a bash
script that already uses jq throughout, so a jq filter fits there. The harness is Python and
already parses every event, so the port keeps jq out of the task image and a subprocess out
of every run, and a last line cut off at the deadline cannot cost the file.

`agent/testdata/pi-execution.json` is that filter's output for `agent/testdata/pi-events.jsonl`,
and `test_pi_harness.py` checks the port against it. If pytorch changes the filter, port the
change and regenerate the file from `agent/`:

    jq -s --arg version 1.8.0 --arg model us.anthropic.claude-haiku-5-5 --argjson duration_ms 4200 \
      --arg error "" --slurpfile results /dev/null -f claude-execution.jq \
      testdata/pi-events.jsonl > testdata/pi-execution.json
