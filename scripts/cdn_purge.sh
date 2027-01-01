#!/usr/bin/env bash
# Purge one site from the CDN after an upload (D262): `bash scripts/cdn_purge.sh [qa|production]`, qa when
# nothing is given. Any other word is refused.
# BUNNY_CDN_KEY and BUNNY_PURGE_API_URL, both secrets, come from the environment. The address holds no query,
# or exactly ?async=true.
# Neither is written in this repository. The runner masks a secret everywhere, its env listing included; the
# add-mask lines also hide a value that reached this script another way.
# The source of this file is tools/workflows/scripts/cdn_purge.sh in the benchmark repository; its
# tests are there.
set -euo pipefail

case "${1:-qa}" in
  qa) target="https://benchmark-qa.aspose.org/*" ;;
  production) target="https://benchmark.aspose.org/*" ;;
  *) echo "::error::CDN not purged: the site to purge is qa or production."; exit 1 ;;
esac
key="${BUNNY_CDN_KEY:-}"
api="${BUNNY_PURGE_API_URL:-}"

if [ -z "$key" ]; then
  echo "::notice::CDN not purged: the secret BUNNY_CDN_KEY is not set. Cached pages may be served until they expire."
  exit 0
fi
echo "::add-mask::$key"
# Before any use: whatever shows the address later in this job is masked.
if [ -n "$api" ]; then echo "::add-mask::$api"; fi
if [ -z "$api" ]; then
  echo "::warning::CDN not purged: the secret BUNNY_PURGE_API_URL is not set."
  exit 0
fi
# The owner's command ends in this query, which is added below. Without it the address is a new string,
# which the runner does not mask on its own.
if [[ "$api" == *"?async=true" ]]; then
  api="${api%"?async=true"}"
  echo "::add-mask::$api"
fi
# Plain http only to this machine, for the tests.
case "$api" in
  *\?*) echo "::error::CDN not purged: BUNNY_PURGE_API_URL must not hold a query other than async=true."; exit 1 ;;
  https://* | http://127.0.0.1:*) ;;
  *) echo "::error::CDN not purged: BUNNY_PURGE_API_URL is not an https address."; exit 1 ;;
esac

# The key goes to curl on stdin, not on its command line. No -S: an error text would print the address.
status="$(printf 'X-Api-Key: %s\n' "$key" |
  curl -s -G -H @- --data-urlencode "url=$target" -o /dev/null -w '%{http_code}' \
    --retry 2 --max-time 120 "$api?async=true")" || true
case "$status" in
  2??) echo "CDN purge accepted for $target (HTTP $status)." ;;
  *) echo "::error::CDN purge of $target failed (HTTP status ${status:-none})."; exit 1 ;;
esac
