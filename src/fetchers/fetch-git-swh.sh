# Builder for fetch-git-swh.nix.
# Inputs (environment): url, rev, requestSave, skipOrigin, swhTimeout,
# outputHash, out.
set -euo pipefail

swhWeb="https://archive.softwareheritage.org"
swhApi="$swhWeb/api/1"
# SWH rejects requests without an explicit User-Agent.
userAgent="fetchGitWithSWH/1.0 (Nix fixed-output fetcher)"

export HOME="$TMPDIR"
export GIT_CONFIG_NOSYSTEM=1
export GIT_TERMINAL_PROMPT=0

log() {
  echo "fetchGitWithSWH: $*" >&2
}

# duration SECONDS: "1h 2m 3s" style.
duration() {
  local s=$1 text=""
  ((s >= 3600)) && text+="$((s / 3600))h "
  ((s >= 60)) && text+="$((s % 3600 / 60))m "
  echo "${text}$((s % 60))s"
}

file_count() {
  find "$1" -type f | wc -l
}

fetch_from_git() {
  local work="$TMPDIR/git"
  rm -rf "$work"
  git init -q "$work" || return 1
  # Check out the blobs byte-for-byte, as SWH stores them: this file has the
  # highest attribute precedence and disables eol/ident/filter conversions.
  printf '* -text -eol -ident -filter -working-tree-encoding\n' \
    > "$work/.git/info/attributes"
  git -C "$work" remote add origin "$url" || return 1

  log "origin: fetching commit $rev from $url"
  if ! git -C "$work" fetch -q --depth 1 origin "$rev"; then
    log "origin: fetching the single commit failed, fetching all branches and tags instead"
    git -C "$work" fetch -q --tags origin '+refs/heads/*:refs/remotes/origin/*' || {
      log "origin: cannot fetch from $url (repository gone, private, or unreachable)"
      return 1
    }
  fi
  git -C "$work" cat-file -e "$rev^{commit}" 2>/dev/null || {
    log "origin: $url does not have commit $rev"
    return 1
  }
  git -C "$work" -c advice.detachedHead=false checkout -q "$rev" || return 1

  # Submodules are not fetched. Git leaves an empty directory for each one;
  # remove it, as SWH's placeholder is removed in fetch_from_swh.
  local mode path removed=0
  while IFS=$'\t' read -r -d '' mode path; do
    [[ "${mode%% *}" == 160000 ]] || continue
    rmdir "$work/$path" || return 1
    removed=$((removed + 1))
  done < <(git -C "$work" ls-tree -r -z "$rev")
  ((removed == 0)) || log "origin: left out $removed submodule(s); submodules are not fetched"

  rm -rf "$work/.git"
  log "origin: checked out $(file_count "$work") files"
  mv "$work" "$out"
}

# swh_request METHOD PATH: sets swhCode and swhBody.
swh_request() {
  swhCode=$(curl -sS -A "$userAgent" -X "$1" --retry 3 --retry-delay 10 \
    -o "$TMPDIR/swh-body" -w '%{http_code}' "$swhApi$2") || swhCode=000
  swhBody=$(cat "$TMPDIR/swh-body" 2>/dev/null || true)
}

swh_error() {
  log "swh: $1 (HTTP $swhCode): $(head -c 300 <<<"$swhBody")"
}

request_save() {
  if [[ -z "$requestSave" ]]; then
    log "swh: commit $rev is not archived in Software Heritage"
    log "swh: set requestSave = true to ask SWH to archive $url, then rebuild once it is archived"
    return
  fi
  log "swh: commit $rev is not archived in Software Heritage; asking SWH to archive $url"
  swh_request POST "/origin/save/git/url/$url/"
  if [[ "$swhCode" != 200 ]]; then
    swh_error "save request for $url failed"
    return
  fi
  log "swh: save request $(jq -r .id <<<"$swhBody") sent:" \
    "request $(jq -r .save_request_status <<<"$swhBody")," \
    "task $(jq -r .save_task_status <<<"$swhBody")"
  log "swh: archiving can take minutes to hours; rebuild once it has finished"
}

fetch_from_swh() {
  log "swh: looking up commit $rev"
  swh_request GET "/revision/$rev/"
  case "$swhCode" in
    200) ;;
    404) request_save; return 1 ;;
    *) swh_error "commit lookup failed"; return 1 ;;
  esac

  local swhid
  swhid="swh:1:dir:$(jq -r .directory <<<"$swhBody")"
  log "swh: commit found ($swhWeb/swh:1:rev:$rev), its file tree is $swhid"

  # The vault packs a tree into one tarball ("cooking"). POST starts it, or
  # returns the existing job's status if it was already requested.
  log "swh: asking the SWH vault for a tarball of $swhid"
  swh_request POST "/vault/flat/$swhid/"
  [[ "$swhCode" == 200 ]] || { swh_error "vault request failed"; return 1; }

  local job status message previous="" start=$SECONDS delay=5 elapsed
  job=$(jq -r .id <<<"$swhBody")
  while :; do
    status=$(jq -r .status <<<"$swhBody")
    message=$(jq -r '.progress_message // empty' <<<"$swhBody")
    elapsed=$((SECONDS - start))

    case "$status" in
      done) break ;;
      new | pending) ;;
      *)
        log "swh: vault job $job $status${message:+: $message}"
        return 1
        ;;
    esac

    if [[ -z "$previous" ]]; then
      log "swh: vault job $job is '$status' ('new' = queued, 'pending' = being packed)"
      log "swh: this can take minutes to hours; waiting up to $(duration "$swhTimeout") (swhTimeout)"
    elif [[ "$status" != "$previous" ]]; then
      log "swh: vault job $job is now '$status'"
    fi
    previous=$status

    if ((elapsed >= swhTimeout)); then
      log "swh: gave up after $(duration "$elapsed"): vault job $job is still '$status'"
      log "swh: the job stays queued at SWH; rebuild later, or raise swhTimeout"
      return 1
    fi
    local wait=$((delay < swhTimeout - elapsed ? delay : swhTimeout - elapsed))
    log "swh: vault job $job still '$status' after $(duration "$elapsed")" \
      "${message:+($message) }- next check in ${wait}s"
    sleep "$wait"
    delay=$((delay * 2 > 60 ? 60 : delay * 2))

    swh_request GET "/vault/flat/$swhid/"
    [[ "$swhCode" == 200 ]] || { swh_error "vault status check failed"; return 1; }
  done
  if [[ -z "$previous" ]]; then
    log "swh: vault job $job is done, the tarball is ready"
  else
    log "swh: vault job $job is done after $(duration "$((SECONDS - start))")"
  fi

  local tarball="$TMPDIR/swh.tar.gz" unpack="$TMPDIR/swh-unpack" fetchUrl
  fetchUrl=$(jq -r .fetch_url <<<"$swhBody")
  log "swh: downloading $fetchUrl"
  start=$SECONDS
  curl -fsSL -A "$userAgent" --retry 3 --retry-delay 10 -o "$tarball" "$fetchUrl" || {
    log "swh: downloading the tarball failed"
    return 1
  }
  log "swh: downloaded $(du -h "$tarball" | cut -f1) in $(duration "$((SECONDS - start))")"

  mkdir "$unpack"
  tar -xzf "$tarball" -C "$unpack" || { log "swh: unpacking the tarball failed"; return 1; }

  # The vault wraps the tree in one top-level directory named after the SWHID.
  shopt -s dotglob nullglob
  local entries=("$unpack"/*)
  shopt -u dotglob nullglob
  if ((${#entries[@]} != 1)) || [[ ! -d "${entries[0]}" ]]; then
    log "swh: unexpected tarball layout: ${entries[*]##*/}"
    return 1
  fi

  # SWH stores each submodule as a dangling symlink to its commit id.
  # Remove it so the tree matches the git path.
  local link removed=0
  while IFS= read -r -d '' link; do
    if [[ "$(readlink "$link")" =~ ^[0-9a-f]{40}$ && ! -e "$link" ]]; then
      rm "$link" || return 1
      removed=$((removed + 1))
    fi
  done < <(find "${entries[0]}" -type l -print0)
  ((removed == 0)) || log "swh: left out $removed submodule(s); submodules are not fetched"

  log "swh: unpacked $(file_count "${entries[0]}") files"
  mv "${entries[0]}" "$out"
}

log "fetching commit $rev of $url (expected hash $outputHash)"

if [[ -n "$skipOrigin" ]]; then
  log "skipOrigin is set: not fetching from $url, using Software Heritage only"
elif fetch_from_git; then
  log "done: fetched $rev from $url; Nix now checks it against the expected hash"
  exit 0
else
  log "could not get $rev from $url, falling back to Software Heritage"
  rm -rf "$out"
fi

if fetch_from_swh; then
  log "done: fetched $rev from Software Heritage; Nix now checks it against the expected hash"
else
  log "failed: could not fetch $rev from $url or from Software Heritage"
  exit 1
fi
