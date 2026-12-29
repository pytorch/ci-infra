#!/usr/bin/env bash
# shellcheck disable=SC2310
#
# Shared helpers: skip helm upgrades when nothing has changed.
#
# Two strategies are provided:
#
#   helm_upgrade_if_changed  — Template-based comparison (YAML diff)
#     Compares `helm template` output against `helm get manifest`.
#     Works well for charts with deterministic templates. NOT suitable
#     for charts that use randAlphaNum, genCA, or other non-deterministic
#     template functions (every render produces different output → false
#     positives on every deploy).
#
#   helm_upgrade_by_input_hash  — Input-hash comparison (Flux-style)
#     Hashes all inputs (values files, --set args, chart version) and
#     stores the hash in a ConfigMap. Compares hashes on next deploy.
#     Immune to non-deterministic template functions. Use this for
#     charts like Harbor that generate random secrets.
#
# Usage:
#   source "$OSDC_UPSTREAM/scripts/helm-upgrade.sh"
#   helm_upgrade_if_changed <release> <namespace> [helm upgrade flags...]
#   helm_upgrade_by_input_hash <release> <namespace> [helm upgrade flags...]
#
# Both support all helm upgrade flags: -f, --set, --set-file, --version,
# --timeout, --wait, --create-namespace, oci:// charts, etc.
#
# Set HELM_FORCE_UPGRADE=1 to bypass both skip mechanisms.
# Set HELM_DIFF_DEBUG=1 to show debug info when changes are detected.
#
# Neither helper skips a release whose status is not `deployed`. A read the
# skip decision needs that keeps failing (HELM_READ_ATTEMPTS tries, default 3,
# HELM_READ_RETRY_SLEEP seconds apart, default 2) returns non-zero without
# upgrading: an unreadable comparison never turns into an upgrade.

#   _helm_read_with_retry <out_file> <err_file> <notfound_regex> <cmd...>
# 0 on success, 3 once stderr matches <notfound_regex>, 1 when all tries fail.
_helm_read_with_retry() {
  local out="$1" err="$2" notfound="$3"
  shift 3
  local attempts="${HELM_READ_ATTEMPTS:-3}"
  local attempt
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    if "$@" >"$out" 2>"$err"; then
      return 0
    fi
    if [[ -n "$notfound" ]] && grep -Eq "$notfound" "$err"; then
      return 3
    fi
    if ((attempt < attempts)); then
      sleep "${HELM_READ_RETRY_SLEEP:-2}"
    fi
  done
  return 1
}

# Print the release status (`deployed`, `failed`, ...) or `absent`.
_helm_release_state() {
  local release="$1" namespace="$2" tmpdir="$3" rc=0
  _helm_read_with_retry "$tmpdir/status.json" "$tmpdir/status.err" 'release: not found' \
    helm status "$release" -n "$namespace" -o json || rc=$?
  if [[ $rc -eq 3 ]]; then
    echo "absent"
    return 0
  fi
  if [[ $rc -ne 0 ]]; then
    echo "  ERROR: helm status failed for '$release' — not upgrading:" >&2
    cat "$tmpdir/status.err" >&2
    return 1
  fi
  local status
  if ! status=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["info"]["status"])' \
    <"$tmpdir/status.json"); then
    echo "  ERROR: could not parse helm status output for '$release' — not upgrading." >&2
    return 1
  fi
  echo "$status"
}

# Set _HELM_STATE to `forced`, `absent` or the release status; announce it.
_helm_prepare() {
  local release="$1" namespace="$2" tmpdir="$3"
  if [[ "${HELM_FORCE_UPGRADE:-}" == "1" ]]; then
    echo "  HELM_FORCE_UPGRADE set — upgrading '$release'..."
    _HELM_STATE="forced"
    return 0
  fi
  _HELM_STATE=$(_helm_release_state "$release" "$namespace" "$tmpdir") || return 1
  case "$_HELM_STATE" in
    deployed) ;;
    absent) echo "  Release '$release' not found — installing..." ;;
    *) echo "  Release '$release' status is '$_HELM_STATE' — upgrading..." ;;
  esac
}

# Run <impl> with a scratch directory that is removed whatever it returns.
_helm_with_tmpdir() {
  local impl="$1" tmpdir rc=0
  shift
  tmpdir=$(mktemp -d) || return 1
  "$impl" "$tmpdir" "$@" || rc=$?
  rm -rf "$tmpdir"
  return "$rc"
}

# --- Input-hash strategy (recommended for non-deterministic charts) ---

# `|| return` keeps a caller's ERR trap working, as in kubectl-apply.sh.
helm_upgrade_by_input_hash() {
  _helm_with_tmpdir _helm_upgrade_by_input_hash_impl "$@" || return
}

_helm_upgrade_by_input_hash_impl() {
  local tmpdir="$1" release="$2" namespace="$3" _HELM_STATE=""
  shift 3

  _helm_prepare "$release" "$namespace" "$tmpdir" || return 1
  if [[ "$_HELM_STATE" == "deployed" ]]; then
    local cmp_rc=0
    _helm_inputs_changed "$tmpdir" "$release" "$namespace" "$@" || cmp_rc=$?
    case "$cmp_rc" in
      0)
        echo "  No input changes — skipping '$release' upgrade."
        return 0
        ;;
      1) echo "  Input changes detected — upgrading '$release'..." ;;
      *) return 1 ;;
    esac
  fi

  local rc=0
  helm upgrade --install "$release" --namespace "$namespace" "$@" || rc=$?
  [[ $rc -eq 0 ]] && _store_input_hash "$release" "$namespace" "$@"
  return "$rc"
}

# Returns 0 when the input hash matches the stored one, 1 when it differs
# or none is stored, 2 when either side cannot be read.
_helm_inputs_changed() {
  local tmpdir="$1" release="$2" namespace="$3"
  shift 3

  # Compute hash of all inputs that affect the upgrade
  local new_hash
  if ! new_hash=$(_compute_input_hash "$@"); then
    echo "  ERROR: could not hash the inputs of '$release' — not upgrading." >&2
    return 2
  fi

  # Fetch stored hash from previous deploy; a missing ConfigMap means no hash
  local stored_hash="" read_rc=0
  _helm_read_with_retry "$tmpdir/hash" "$tmpdir/hash.err" 'NotFound' \
    kubectl get configmap "osdc-helm-hash-${release}" \
    -n "$namespace" -o jsonpath='{.data.hash}' || read_rc=$?
  case "$read_rc" in
    0) stored_hash=$(<"$tmpdir/hash") ;;
    3) ;;
    *)
      echo "  ERROR: could not read configmap/osdc-helm-hash-${release} — not upgrading '$release':" >&2
      cat "$tmpdir/hash.err" >&2
      return 2
      ;;
  esac

  if [[ "$new_hash" == "$stored_hash" ]]; then
    return 0
  fi

  if [[ "${HELM_DIFF_DEBUG:-}" == "1" ]]; then
    echo "  [DEBUG] Input hash changed: ${stored_hash:-<none>} → $new_hash" >&2
  fi
  return 1
}

# Compute a SHA-256 hash of all Helm upgrade inputs:
# - Content of values files (-f / --values)
# - All --set, --set-string, --set-json, --set-file args (sorted for stability)
# - Chart reference and --version
_compute_input_hash() {
  local hash_input=""
  local skip_next=false
  local next_is_values=false
  local next_is_set=""
  local next_is_set_file=false
  local next_is_version=false
  local sets=()

  for arg in "$@"; do
    if $skip_next; then
      skip_next=false
      continue
    fi
    if $next_is_values; then
      next_is_values=false
      # Hash the file content, not the path (path may differ across machines)
      if [[ -f "$arg" ]]; then
        hash_input+="values:$(sha256sum "$arg" | cut -c1-64);"
      fi
      continue
    fi
    if [[ -n "$next_is_set" ]]; then
      sets+=("${next_is_set}:$arg")
      next_is_set=""
      continue
    fi
    if $next_is_set_file; then
      next_is_set_file=false
      # Hash the file content for --set-file args
      local key="${arg%%=*}"
      local file="${arg#*=}"
      if [[ -f "$file" ]]; then
        sets+=("set-file:${key}=$(sha256sum "$file" | cut -c1-64)")
      else
        sets+=("set-file:$arg")
      fi
      continue
    fi
    if $next_is_version; then
      next_is_version=false
      hash_input+="version:$arg;"
      continue
    fi

    case "$arg" in
      -f | --values)
        next_is_values=true
        ;;
      -f=* | --values=*)
        local file="${arg#*=}"
        [[ -f "$file" ]] && hash_input+="values:$(sha256sum "$file" | cut -c1-64);"
        ;;
      --set)
        next_is_set="set"
        ;;
      --set-string)
        next_is_set="set-string"
        ;;
      --set-json)
        next_is_set="set-json"
        ;;
      --set=*)
        sets+=("set:${arg#*=}")
        ;;
      --set-string=*)
        sets+=("set-string:${arg#*=}")
        ;;
      --set-json=*)
        sets+=("set-json:${arg#*=}")
        ;;
      --set-file)
        next_is_set_file=true
        ;;
      --set-file=*)
        local val="${arg#*=}"
        local key="${val%%=*}"
        local file="${val#*=}"
        if [[ -f "$file" ]]; then
          sets+=("set-file:${key}=$(sha256sum "$file" | cut -c1-64)")
        else
          sets+=("set-file:$val")
        fi
        ;;
      --version)
        next_is_version=true
        ;;
      --version=*)
        hash_input+="version:${arg#*=};"
        ;;
      # Skip flags that don't affect rendered output
      --wait | --create-namespace | --timeout | --timeout=* | \
        --history-max | --history-max=* | --burst-limit | --burst-limit=* | \
        --qps | --qps=*)
        case "$arg" in
          --timeout | --history-max | --burst-limit | --qps)
            skip_next=true
            ;;
          *) ;;
        esac
        ;;
      *)
        # Chart reference (e.g., harbor/harbor, oci://...) or other positional arg
        hash_input+="arg:$arg;"
        ;;
    esac
  done

  # Sort --set args for stability (order shouldn't matter for same result)
  local sorted_sets
  sorted_sets=$(printf '%s\n' "${sets[@]}" | LC_ALL=C sort)
  hash_input+="$sorted_sets"

  echo -n "$hash_input" | sha256sum | cut -c1-64
}

# Store the input hash in a ConfigMap for the next deploy to compare against
_store_input_hash() {
  local release="$1"
  local namespace="$2"
  shift 2
  local hash
  hash=$(_compute_input_hash "$@")
  if ! kubectl create configmap "osdc-helm-hash-${release}" \
    -n "$namespace" --from-literal=hash="$hash" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null 2>&1; then
    echo "  Warning: failed to store input hash for '$release' — next deploy will re-upgrade" >&2
  fi
}

# --- Template-based strategy (for deterministic charts) ---

helm_upgrade_if_changed() {
  _helm_with_tmpdir _helm_upgrade_if_changed_impl "$@" || return
}

_helm_upgrade_if_changed_impl() {
  local tmpdir="$1" release="$2" namespace="$3" _HELM_STATE=""
  shift 3
  # Remaining args are the full set of helm upgrade flags

  _helm_prepare "$release" "$namespace" "$tmpdir" || return 1
  if [[ "$_HELM_STATE" == "deployed" ]]; then
    local cmp_rc=0
    _helm_manifest_changed "$tmpdir" "$release" "$namespace" "$@" || cmp_rc=$?
    case "$cmp_rc" in
      0)
        echo "  No changes detected — skipping '$release' upgrade."
        return 0
        ;;
      1) echo "  Changes detected — upgrading '$release'..." ;;
      *) return 1 ;;
    esac
  fi

  helm upgrade --install "$release" --namespace "$namespace" "$@"
}

# Returns 0 when the rendered chart matches the live manifest, 1 when it
# differs, 2 when either side cannot be read or compared.
_helm_manifest_changed() {
  local tmpdir="$1" release="$2" namespace="$3"
  shift 3

  # Build template args: strip --wait, --timeout, --history-max,
  # --create-namespace (not valid for helm template)
  local template_args=()
  local skip_next=false
  for arg in "$@"; do
    if $skip_next; then
      skip_next=false
      continue
    fi
    case "$arg" in
      --wait | --create-namespace | --timeout=* | --history-max=* | --burst-limit=* | --qps=*) ;;
      --timeout | --history-max | --burst-limit | --qps) skip_next=true ;;
      *) template_args+=("$arg") ;;
    esac
  done

  # Render the proposed template
  local proposed="$tmpdir/proposed.yaml"
  if ! _helm_read_with_retry "$proposed" "$tmpdir/template.err" '' \
    helm template "$release" --namespace "$namespace" --no-hooks "${template_args[@]}"; then
    echo "  ERROR: helm template failed for '$release' — not upgrading:" >&2
    cat "$tmpdir/template.err" >&2
    return 2
  fi

  # Get the live manifest
  local current="$tmpdir/current.yaml"
  if ! _helm_read_with_retry "$current" "$tmpdir/manifest.err" '' \
    helm get manifest "$release" -n "$namespace"; then
    echo "  ERROR: helm get manifest failed for '$release' — not upgrading:" >&2
    cat "$tmpdir/manifest.err" >&2
    return 2
  fi

  # Compare using YAML-aware diff (handles key ordering, whitespace, comments)
  local script_dir diff_rc=0
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  uv run "$script_dir/yaml-diff.py" "$proposed" "$current" 2>"$tmpdir/yaml-diff.err" || diff_rc=$?
  case "$diff_rc" in
    0) return 0 ;;
    1)
      if [[ "${HELM_DIFF_DEBUG:-}" == "1" ]]; then
        echo "  [DEBUG] Diff between proposed and current:" >&2
        diff <(grep -v '^#' "$proposed" | sort) <(grep -v '^#' "$current" | sort) >&2 || true
      fi
      return 1
      ;;
    *)
      echo "  ERROR: yaml-diff.py failed for '$release' (exit ${diff_rc}) — not upgrading:" >&2
      cat "$tmpdir/yaml-diff.err" >&2
      return 2
      ;;
  esac
}
