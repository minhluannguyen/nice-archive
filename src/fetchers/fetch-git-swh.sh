# Builder for fetch-git-swh.nix.
# Inputs (environment): url, rev, fileList, requestSave, skipOrigin,
# swhTimeout, outputHash, out.
set -euo pipefail

swhWeb="https://archive.softwareheritage.org"
swhApi="$swhWeb/api/1"
# SWH rejects requests without an explicit User-Agent.
userAgent="fetchGitWithSWH/1.0 (Nix fixed-output fetcher)"
# SWH allows 120 API requests per hour per IP address without a token, shared
# by every build on the machine.
#
# Most SWH API requests to spend fetching file by file: one per folder listed
# and one per file. Above that, ask the vault for a tarball instead. Measured
# on the GitHub sources the cases fetch, PoC repositories need 8-20 requests
# and most target projects need 130 or more (up to about 13000), so 50 sends
# PoCs and short `files` lists file by file and big trees to the vault. It also
# keeps one fetch well under the hourly limit, and takes about 30-40 seconds.
swhMaxRequests=50
# Requests kept for the vault when fetching file by file is not possible. A
# 30-minute wait costs about 20: the request, about 18 status checks (at most
# one every 2 minutes), and the download.
swhReserve=20

export HOME="$TMPDIR"
export GIT_CONFIG_NOSYSTEM=1
export GIT_TERMINAL_PROMPT=0

# Paths to keep, relative to the repository root. Empty keeps the whole tree.
wanted=()
[[ -z "${fileList:-}" ]] || mapfile -t wanted <<<"$fileList"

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
  find "$1" ! -type d | wc -l
}

# in_tree DIR PATH: PATH exists in DIR without going through a symlink.
in_tree() {
  local dir=$1 prefix="" comp
  local -a comps
  IFS=/ read -ra comps <<<"$2"
  for comp in "${comps[@]::${#comps[@]}-1}"; do
    prefix+="$comp"
    [[ -d "$dir/$prefix" && ! -L "$dir/$prefix" ]] || return 1
    prefix+=/
  done
  [[ -e "$dir/$2" || -L "$dir/$2" ]]
}

# select_paths DIR: keep only the wanted paths in DIR. Returns 2 if one of
# them is not in the commit.
select_paths() {
  local dir=$1 selected="$TMPDIR/selected" path
  ((${#wanted[@]})) || return 0
  for path in "${wanted[@]}"; do
    in_tree "$dir" "$path" || {
      log "$path is not in commit $rev (or is inside a submodule)"
      return 2
    }
  done
  rm -rf "$selected"
  mkdir "$selected"
  (cd "$dir" && cp -a --parents -- "${wanted[@]}" "$selected") || return 1
  rm -rf "$dir"
  mv "$selected" "$dir"
}

# --- Original remote ------------------------------------------------------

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
  # remove it, as the SWH paths leave submodules out too.
  local mode path removed=0
  while IFS=$'\t' read -r -d '' mode path; do
    [[ "${mode%% *}" == 160000 ]] || continue
    rmdir "$work/$path" || return 1
    removed=$((removed + 1))
  done < <(git -C "$work" ls-tree -r -z "$rev")
  ((removed == 0)) || log "origin: left out $removed submodule(s); submodules are not fetched"

  rm -rf "$work/.git"
  select_paths "$work" || return
  log "origin: checked out $(file_count "$work") files"
  mv "$work" "$out"
}

# --- Software Heritage API --------------------------------------------------

swhRequests=0
swhRemaining=""

# swh_call METHOD PATH FILE: writes the response body to FILE and sets
# swhCode and swhRemaining (requests left in the current rate-limit window).
swh_call() {
  swhRequests=$((swhRequests + 1))
  rm -f "$TMPDIR/swh-headers"
  swhCode=$(curl -sS -A "$userAgent" -X "$1" --retry 3 --retry-delay 10 \
    -D "$TMPDIR/swh-headers" -o "$3" -w '%{http_code}' "$swhApi$2") || swhCode=000
  local remaining
  remaining=$(sed -n 's/^x-ratelimit-remaining: *\([0-9]*\).*/\1/Ip' \
    "$TMPDIR/swh-headers" 2>/dev/null | tail -n 1 || true)
  [[ -z "$remaining" ]] || swhRemaining=$remaining
}

# swh_request METHOD PATH: sets swhCode and swhBody.
swh_request() {
  swh_call "$1" "$2" "$TMPDIR/swh-body"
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

# --- SWH, file by file ------------------------------------------------------
# First list the folders and collect the files to download, without
# downloading any. Stop as soon as the requests needed would go over the
# budget. Each folder listing and each file is one request.

planIds=() planModes=() planPaths=() planDirs=()
declare -A planned=()
swhBudget=0 planStart=0 submodules=0

# has_budget N: N more requests fit in the budget, counting the files
# already planned.
has_budget() {
  ((swhBudget - (swhRequests - planStart) - ${#planIds[@]} >= $1))
}

# list_dir ID: sets `listing` to the file holding the listing of folder ID.
list_dir() {
  listing="$TMPDIR/swh-dirs/$1.json"
  [[ ! -e "$listing" ]] || return 0
  has_budget 1 || return 3
  swh_call GET "/directory/$1/" "$listing.part"
  if [[ "$swhCode" != 200 ]]; then
    swhBody=$(cat "$listing.part" 2>/dev/null || true)
    swh_error "listing folder $1 failed"
    return 1
  fi
  mv "$listing.part" "$listing"
}

# add_entry TYPE PERMS TARGET PATH: plan one listing entry.
add_entry() {
  local type=$1 mode target=$3 path=$4
  mode=$(printf '%o' "$2")
  [[ -z "${planned[$path]:-}" ]] || return 0
  case "$type" in
    file)
      has_budget 1 || return 3
      planned[$path]=1
      planIds+=("$target")
      planModes+=("$mode")
      planPaths+=("$path")
      ;;
    dir) plan_tree "$target" "$path" ;;
    rev)
      # A submodule. Left out, as on the other paths.
      planned[$path]=1
      submodules=$((submodules + 1))
      ;;
    *)
      log "swh: $path has an unknown entry type '$type'"
      return 1
      ;;
  esac
}

# plan_tree ID PATH: plan folder ID and everything under it, at PATH.
plan_tree() {
  local id=$1 prefix=$2 entries
  list_dir "$id" || return
  planDirs+=("$prefix")
  # One `add_entry ...` command per entry, quoted by jq.
  entries=$(jq -r --arg p "$prefix" '.[] |
    "add_entry \(.type | @sh) \(.perms) \(.target | @sh) \(
      (if $p == "" then .name else $p + "/" + .name end) | @sh) || return"' \
    "$listing") || return 1
  eval "$entries"
}

# plan_path PATH: plan one wanted path, listing only the folders on its way.
plan_path() {
  local path=$1 id=$rootDir prefix="" entry type i last
  local -a comps
  IFS=/ read -ra comps <<<"$path"
  last=$((${#comps[@]} - 1))
  for ((i = 0; i <= last; i++)); do
    list_dir "$id" || return
    entry=$(jq -c --arg n "${comps[i]}" 'map(select(.name == $n)) | .[0] // empty' "$listing") \
      || return 1
    prefix+="${prefix:+/}${comps[i]}"
    if [[ -z "$entry" ]]; then
      if [[ "$prefix" == "$path" ]]; then
        log "swh: $path is not in commit $rev"
      else
        log "swh: $path is not in commit $rev ($prefix does not exist)"
      fi
      return 2
    fi
    type=$(jq -r .type <<<"$entry")
    if ((i < last)); then
      if [[ "$type" != dir ]]; then
        log "swh: $path is not in commit $rev ($prefix is not a folder)"
        return 2
      fi
      id=$(jq -r .target <<<"$entry")
    elif [[ "$type" == rev ]]; then
      log "swh: $path is not in commit $rev (it is a submodule, and submodules are not fetched)"
      return 2
    else
      add_entry "$type" "$(jq -r .perms <<<"$entry")" "$(jq -r .target <<<"$entry")" "$path" \
        || return
    fi
  done
}

# blob_id FILE: the git object id of FILE's content.
blob_id() {
  { printf 'blob %d\0' "$(stat -c %s "$1")"; cat "$1"; } | sha1sum | cut -d ' ' -f 1
}

# fetch_swh_files DIR_ID: returns 0 on success, 2 if a wanted path is not in
# the commit, 3 if it needs more requests than the budget, 1 otherwise.
fetch_swh_files() {
  rootDir=$1
  planStart=$swhRequests
  swhBudget=$swhMaxRequests
  if [[ -n "$swhRemaining" ]] && ((swhRemaining - swhReserve < swhBudget)); then
    swhBudget=$((swhRemaining - swhReserve > 0 ? swhRemaining - swhReserve : 0))
    log "swh: $swhRemaining API requests left this hour; keeping $swhReserve for the vault"
  fi
  log "swh: listing the files to fetch them one by one (at most $swhBudget requests)"

  mkdir -p "$TMPDIR/swh-dirs"
  local rc=0 path
  if ((${#wanted[@]})); then
    for path in "${wanted[@]}"; do
      plan_path "$path" || { rc=$?; break; }
    done
  else
    plan_tree "$rootDir" "" || rc=$?
  fi
  if ((rc == 3)); then
    log "swh: too many files to fetch one by one: more than $swhBudget requests" \
      "(the limit for fetching file by file)"
    return 3
  fi
  ((rc == 0)) || return $rc

  log "swh: ${#planIds[@]} files to download; listing the folders took" \
    "$((swhRequests - planStart)) requests"

  local dest="$TMPDIR/swh-files" blob="$TMPDIR/swh-blob" dir i file start=$SECONDS
  rm -rf "$dest"
  mkdir "$dest"
  for dir in "${planDirs[@]}"; do
    mkdir -p "$dest/$dir" || return 1
  done
  for i in "${!planIds[@]}"; do
    file="$dest/${planPaths[i]}"
    swh_call GET "/content/sha1_git:${planIds[i]}/raw/" "$blob"
    if [[ "$swhCode" != 200 ]]; then
      swhBody=$(head -c 300 "$blob" 2>/dev/null || true)
      swh_error "downloading ${planPaths[i]} failed"
      return 1
    fi
    if [[ "$(blob_id "$blob")" != "${planIds[i]}" ]]; then
      log "swh: ${planPaths[i]} does not match its git id ${planIds[i]}"
      return 1
    fi
    mkdir -p "$(dirname "$file")" || return 1
    case "${planModes[i]}" in
      120000) ln -s "$(cat "$blob")" "$file" && rm "$blob" ;;
      100755) mv "$blob" "$file" && chmod 755 "$file" ;;
      *) mv "$blob" "$file" && chmod 644 "$file" ;;
    esac || return 1
    if (((i + 1) % 25 == 0)); then
      log "swh: downloaded $((i + 1)) of ${#planIds[@]} files"
    fi
  done
  ((submodules == 0)) || log "swh: left out $submodules submodule(s); submodules are not fetched"
  log "swh: downloaded ${#planIds[@]} files in $(duration "$((SECONDS - start))")," \
    "$((swhRequests - planStart)) requests in all"
  mv "$dest" "$out"
}

# --- SWH vault ----------------------------------------------------------------

# fetch_swh_vault DIR_ID: returns 0 on success, 2 if a wanted path is not in
# the commit, 1 otherwise.
fetch_swh_vault() {
  local swhid="swh:1:dir:$1"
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
    # Each check is one API request; checking every 2 minutes at most keeps
    # a long wait within the rate limit.
    delay=$((delay * 2 > 120 ? 120 : delay * 2))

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

  select_paths "${entries[0]}" || return
  log "swh: unpacked $(file_count "${entries[0]}") files"
  mv "${entries[0]}" "$out"
}

# fetch_from_swh: returns 0 on success, 2 if a wanted path is not in the
# commit, 1 otherwise.
fetch_from_swh() {
  log "swh: looking up commit $rev"
  swh_request GET "/revision/$rev/"
  case "$swhCode" in
    200) ;;
    404) request_save; return 1 ;;
    *) swh_error "commit lookup failed"; return 1 ;;
  esac

  local dirId rc=0
  dirId=$(jq -r .directory <<<"$swhBody")
  log "swh: commit found ($swhWeb/swh:1:rev:$rev), its file tree is swh:1:dir:$dirId"

  fetch_swh_files "$dirId" || rc=$?
  case $rc in
    0 | 2) return $rc ;;
    3) log "swh: asking the vault for a tarball instead" ;;
    *) log "swh: fetching file by file failed; asking the vault for a tarball instead" ;;
  esac
  fetch_swh_vault "$dirId"
}

# --- Main ---------------------------------------------------------------------

log "fetching commit $rev of $url (expected hash $outputHash)"
if ((${#wanted[@]})); then
  log "keeping only: ${wanted[*]}"
fi

rc=0
if [[ -n "$skipOrigin" ]]; then
  log "skipOrigin is set: not fetching from $url, using Software Heritage only"
else
  fetch_from_git || rc=$?
  if ((rc == 0)); then
    log "done: fetched $rev from $url; Nix now checks it against the expected hash"
    exit 0
  elif ((rc == 2)); then
    log "failed: fix the file list (Software Heritage has the same tree, so it is not tried)"
    exit 1
  fi
  log "could not get $rev from $url, falling back to Software Heritage"
  rm -rf "$out"
fi

rc=0
fetch_from_swh || rc=$?
if ((rc == 0)); then
  log "done: fetched $rev from Software Heritage; Nix now checks it against the expected hash"
elif ((rc == 2)); then
  log "failed: fix the file list"
  exit 1
else
  log "failed: could not fetch $rev from $url or from Software Heritage"
  exit 1
fi
