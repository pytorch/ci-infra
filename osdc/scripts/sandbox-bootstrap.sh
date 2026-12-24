#!/usr/bin/env bash
# A first install or pre-drain dispatcher has no drain volume. Once mounted,
# losing the ConfigMap must not silently reset a maintenance pause.
require_sandbox_bootstrap() {
  local mounted
  mounted=$(kubectl -n ai-sandbox get deployment sandbox-dispatcher --ignore-not-found \
    -o 'go-template={{range .spec.template.spec.volumes}}{{if .configMap}}{{println .configMap.name}}{{end}}{{end}}') || return 1
  if [[ "$mounted" == *sandbox-drain* ]]; then
    echo 'Missing ai-sandbox/sandbox-drain on an existing installation. Restore a paused state before deploying.' >&2
    return 1
  fi
}
