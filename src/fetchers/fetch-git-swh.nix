# Fetch a git revision from its original remote and fall back to Software
# Heritage (SWH) when the remote is gone or no longer serves the commit.
#
# The result is the raw git tree of `rev` without `.git` (no submodules, no
# LFS, no `.gitattributes` checkout conversions), so both paths produce the
# same content and the same `hash`. In SWH, a revision id is the git commit
# SHA-1, so no SWH identifier is needed.
{ pkgs
, owner ? null
, repo ? null
, domain ? "github.com"
  # Full origin URL; overrides owner/repo/domain.
, url ? null
  # Full 40-character commit SHA (tags and branches are not supported).
, rev
, hash
, name ? "source"
  # Paths (files or folders) to keep, relative to the repository root.
  # null keeps the whole tree.
, files ? null
  # Ask SWH to archive the origin when the commit is missing there.
, requestSave ? false
  # Skip the original remote and fetch from SWH only.
, skipOrigin ? false
  # Seconds to wait for the SWH vault to prepare the tarball.
, swhTimeout ? 1800
}:

let
  inherit (pkgs) lib;

  originUrl =
    if url != null then url
    else if owner != null && repo != null then "https://${domain}/${owner}/${repo}"
    else throw "fetchGitWithSWH: set either `url`, or both `owner` and `repo`.";

  isCommitSha = builtins.match "[0-9a-f]{40}" rev != null;

  # "poc/" and "poc" are the same folder.
  normalize = path: lib.removeSuffix "/" path;
  isBadPath = path:
    !builtins.isString path
    || lib.hasPrefix "/" path
    || lib.hasInfix "\n" path
    || lib.any (part: part == "" || part == "." || part == "..")
      (lib.splitString "/" (normalize path));
  badPaths = lib.filter isBadPath files;

  fileList =
    if files == null then ""
    else if !builtins.isList files || files == [ ] then
      throw "fetchGitWithSWH: `files` must be a non-empty list of paths, or null for the whole tree."
    else if badPaths != [ ] then
      throw "fetchGitWithSWH: `files` must hold paths relative to the repository root, without `.` or `..`; got ${builtins.toJSON badPaths}."
    else lib.concatStringsSep "\n" (lib.unique (map normalize files));
in
if !isCommitSha then
  throw "fetchGitWithSWH: `rev` must be a full 40-character lowercase commit SHA, got \"${rev}\"."
else
  pkgs.stdenvNoCC.mkDerivation {
    inherit name rev fileList requestSave skipOrigin swhTimeout;
    url = originUrl;

    nativeBuildInputs = with pkgs; [ git curl jq gnutar gzip ];
    buildCommand = "${pkgs.runtimeShell} ${./fetch-git-swh.sh}";

    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    GIT_SSL_CAINFO = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    impureEnvVars = pkgs.lib.fetchers.proxyImpureEnvVars or [ ];

    outputHashMode = "recursive";
    outputHash = hash;

    preferLocalBuild = true;

    passthru = {
      inherit rev;
      url = originUrl;
      swhid = "swh:1:rev:${rev}";
    };
  }
