# pi, as pytorch runs it

Copied unchanged from pytorch/pytorch `.github/actions/pi-agent/` at
`649ef464a7bc62efdde23b3edc25208c78803e58` (main, 2026-12-11), which pins
`@earendil-works/pi-coding-agent` 1.8.0 (pytorch/pytorch#208993).

- `package.json`, `package-lock.json`: the pi install. `agent/Dockerfile` runs
  `npm ci --ignore-scripts` against them into `/opt/pi`.

To move pi, take both files from a newer pytorch commit (or run
`npm install --package-lock-only --ignore-scripts` with the new version) and update the
commit above.
