#!/usr/bin/env bash
# shellcheck disable=SC2310
#
# Shared helper: skip kubectl apply when nothing has changed.
#
# Usage:
#   source "$OSDC_UPSTREAM/scripts/kubectl-apply.sh"
#   kubectl_apply_if_changed [kubectl apply args...]
#
# Runs kubectl diff first to check for changes. If the resources are
# already up-to-date, skips the apply entirely (no unnecessary writes,
# no spurious last-applied-configuration updates).
#
# Accepts the same arguments as kubectl apply: -f file.yaml, -k dir/,
# -f -, --server-side, --force-conflicts, etc.
#
# When -f - is used (piped input), stdin is buffered to a temp file so
# both diff and apply can read it.
#
# The function preserves the caller's set -e behavior: if kubectl apply
# fails, it returns non-zero so the caller's error handling applies.
#
#   kubectl_apply_secret_if_changed [kubectl apply args...]
#
# Same as kubectl_apply_if_changed, for manifests holding Secret data:
# kubectl's own output is never forwarded, because a rejected patch echoes
# the submitted object (base64 values included) in its error. On failure
# only a fixed message with the label and exit code goes to stderr.
#
#   kubectl_ensure_namespace <namespace>
#
# Creates the namespace only when the API confirms it is missing, and
# tolerates a concurrent creator. Any other read or create error is
# printed and returned as non-zero, never ignored.

# `|| return`: without it, set -e exits inside the wrapper and a caller's ERR
# trap, which records failed deploys, never runs.
kubectl_apply_if_changed() {
  _kubectl_apply_if_changed_impl false "$@" || return
}

kubectl_apply_secret_if_changed() {
  _kubectl_apply_if_changed_impl true "$@" || return
}

_kubectl_apply_if_changed_impl() {
  local secret="$1"
  shift
  local args=("$@")
  local tmpfile=""
  local label=""

  # Extract a descriptive label from the args for log messages
  for i in "${!args[@]}"; do
    case "${args[$i]}" in
      -f | -k)
        if [[ -n "${args[$((i + 1))]:-}" && "${args[$((i + 1))]}" != "-" ]]; then
          label="${args[$((i + 1))]}"
        fi
        ;;
      *) ;;
    esac
  done

  # Buffer stdin when -f - is used so both diff and apply can read it
  for i in "${!args[@]}"; do
    if [[ "${args[$i]}" == "-" ]]; then
      local prev_idx=$((i - 1))
      if [[ "${args[$prev_idx]:-}" == "-f" ]]; then
        tmpfile=$(mktemp) || return 1
        if ! cat >"$tmpfile"; then
          rm -f "$tmpfile"
          return 1
        fi
        args[i]="$tmpfile"
        [[ -z "$label" ]] && label="(stdin)"
      fi
    fi
  done

  label="${label:-resources}"

  # kubectl diff exit codes:
  #   0 = no differences
  #   1 = differences found
  #  >1 = error (e.g. resource doesn't exist yet, API error)
  local diff_rc=0
  kubectl diff "${args[@]}" &>/dev/null || diff_rc=$?

  local rc=0
  if [[ $diff_rc -eq 0 ]]; then
    echo "  No changes — skipping apply for ${label}."
  elif [[ $diff_rc -eq 1 ]]; then
    echo "  Changes detected — applying ${label}..."
    _kubectl_apply_run "$secret" "$label" "${args[@]}" || rc=$?
  else
    echo "  Diff check failed (rc=${diff_rc}) — applying ${label}..."
    _kubectl_apply_run "$secret" "$label" "${args[@]}" || rc=$?
  fi

  [[ -n "$tmpfile" ]] && rm -f "$tmpfile"
  return "$rc"
}

_kubectl_apply_run() {
  local secret="$1" label="$2"
  shift 2
  if [[ "$secret" != "true" ]]; then
    kubectl apply "$@"
    return
  fi
  local rc=0
  kubectl apply "$@" >/dev/null 2>&1 || rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "ERROR: kubectl apply failed for ${label} (exit ${rc}); output suppressed to protect Secret data" >&2
  fi
  return "$rc"
}

kubectl_ensure_namespace() {
  local ns="$1"
  local err rc=0
  err=$(kubectl get namespace "$ns" 2>&1 >/dev/null) || rc=$?
  if [[ $rc -eq 0 ]]; then
    return 0
  fi
  if [[ "$err" != *NotFound* ]]; then
    echo "ERROR: failed to read namespace '${ns}' (exit ${rc}):" >&2
    printf '%s\n' "$err" >&2
    return "$rc"
  fi

  rc=0
  err=$(kubectl create namespace "$ns" 2>&1 >/dev/null) || rc=$?
  if [[ $rc -eq 0 ]]; then
    echo "  Created namespace ${ns}."
    return 0
  fi
  if [[ "$err" == *AlreadyExists* ]]; then
    return 0
  fi
  echo "ERROR: failed to create namespace '${ns}' (exit ${rc}):" >&2
  printf '%s\n' "$err" >&2
  return "$rc"
}
