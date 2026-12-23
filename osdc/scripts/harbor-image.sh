#!/usr/bin/env bash
#
# Shared helpers for content-addressed images pushed to Harbor.
#
# Usage:
#   source "$OSDC_UPSTREAM/scripts/harbor-image.sh"
#   TAG=$(find <dirs> -type f ... -print0 | hash_files_content)
#   harbor_image_exists "localhost:8081/osdc/<name>:${TAG}"
#
# hash_files_content
#   Reads NUL-separated file paths on stdin and prints the first 12 hex
#   chars of the SHA-256 of their concatenated contents, in byte order
#   of the paths. The C locale keeps the order (and so the tag) identical
#   on every machine, whatever locale the deploy runs under.
#
# harbor_image_exists <image_ref>
#   Return codes:
#     0  the manifest exists
#     1  the registry confirmed the image is missing
#     2  lookup failed for another reason after retries (diagnostic on stderr)
#   Callers must treat 2 as a failure, never as "missing": a transient
#   registry error would otherwise rebuild and re-push an existing image.
#   HARBOR_IMAGE_RETRY_SLEEP overrides the seconds between attempts.

hash_files_content() {
  LC_ALL=C sort -z | LC_ALL=C xargs -0 cat | sha256sum | cut -c1-12
}

harbor_image_exists() {
  local image_ref="$1"
  local max_attempts=3
  local attempt err rc
  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    rc=0
    err=$(crane manifest "$image_ref" --insecure 2>&1 >/dev/null) || rc=$?
    if ((rc == 0)); then
      return 0
    fi
    if grep -Eq 'MANIFEST_UNKNOWN|NAME_UNKNOWN|NOT_FOUND|(^|[^0-9A-Za-z])404([^0-9A-Za-z]|$)' <<<"$err"; then
      return 1
    fi
    if ((attempt < max_attempts)); then
      sleep "${HARBOR_IMAGE_RETRY_SLEEP:-2}"
    fi
  done
  echo "ERROR: crane manifest ${image_ref} failed after ${max_attempts} attempts (exit ${rc}):" >&2
  printf '%s\n' "$err" >&2
  return 2
}
