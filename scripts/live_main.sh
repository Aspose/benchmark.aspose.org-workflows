# Sourced by deploy-prod.yml and rollback.yml. A run that waited for the owner's approval was checked out at the
# commit it was started on, so what may have changed since is read again (blueprint B28).

# releases/live.json as main has it now. HEAD moves to main too, so that a record can be committed and pushed;
# the scripts in the folder stay those of the approved run.
read_live() {
  local auth
  auth="$(printf 'x-access-token:%s' "${PUSH_TOKEN:?}" | base64 -w0)"
  echo "::add-mask::$auth"
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
    GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $auth" git fetch -q --depth=1 origin main
  git reset -q --mixed FETCH_HEAD
  git checkout -q FETCH_HEAD -- releases/live.json
}

private_api() { # url, accept
  curl -sL --fail -H "Authorization: Bearer ${BENCHMARK_REPO_TOKEN}" -H "Accept: $2" "$1"
}

# The release of a digest, verified and unpacked into a folder.
fetch_release_site() { # digest, folder
  local url
  mkdir -p "$2"
  url="$(private_api "https://api.github.com/repos/${PRIVATE_REPO}/releases/tags/release-$1" application/vnd.github+json \
    | jq -r --arg name "site-$1.tar.zst" '.assets[] | select(.name==$name) | .url')"
  private_api "$url" application/octet-stream > "$2.tar.zst"
  if [ "$(sha256sum < "$2.tar.zst" | cut -d' ' -f1)" != "$1" ]; then
    echo "::error::release-$1 holds a tarball with another digest"; return 1
  fi
  tar --use-compress-program=unzstd -xf "$2.tar.zst" -C "$2"
}

# The correction records as main of the private repository has them now.
fetch_corrections() { # folder
  local list name
  mkdir -p "$1"
  list="$(private_api "https://api.github.com/repos/${PRIVATE_REPO}/contents/registry/publication/corrections?ref=main" \
    application/vnd.github+json)"
  # The listing stops at 1000 files: then the records would be read in part, so the run stops instead.
  if [ "$(jq 'length' <<< "$list")" -ge 1000 ]; then
    echo "::error::too many correction records to list"; return 1
  fi
  for name in $(jq -r '.[] | select(.name | endswith(".json")) | .name' <<< "$list" | tr -d '\r'); do
    private_api "https://api.github.com/repos/${PRIVATE_REPO}/contents/registry/publication/corrections/$name?ref=main" \
      application/vnd.github.raw > "$1/$name"
  done
}
