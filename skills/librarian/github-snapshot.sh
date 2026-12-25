#!/bin/sh
# github-snapshot.sh OWNER REPO REF DIR
#
# Put the files of a GitHub repository, as they are at REF (a branch, a tag or a commit),
# into DIR, through librarian. Nothing passes through the model: the archive comes down
# as bytes and is unpacked here. Edit the files in DIR in place, then send what changed
# with github-push.sh, which compares against what this script recorded.
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 4 ] || die "usage: github-snapshot.sh OWNER REPO REF DIR"
owner=$1 repo=$2 ref=$3 dir=$4
[ ! -e "$dir" ] || [ -z "$(ls -A "$dir" 2> /dev/null)" ] || die "$dir is not empty"
mkdir -p "$dir/.librarian"
work=$dir/.librarian
where=$(printf '"owner":%s,"repo":%s' "$(json "$owner")" "$(json "$repo")")

# Which commit REF is now: everything later is said relative to it.
printf '{"api":"github","operation":"repos_get-commit","args":{%s,"ref":%s}}' \
  "$where" "$(json "$ref")" > "$work/ask.json"
ask "$work/ask.json" /v1/raw "$work/commit.json" \
  || die "the commit of $ref could not be read${status:+ (HTTP $status)}: $(head -c 400 "$work/commit.json")"
flat=$(tr -d ' \n\r\t' < "$work/commit.json")
commit=$(printf '%s' "$flat" | sed -n 's/^{"sha":"\([0-9a-f]\{40\}\)".*/\1/p')
tree=$(printf '%s' "$flat" | sed -n 's/.*"tree":{"sha":"\([0-9a-f]\{40\}\)".*/\1/p')
[ -n "$commit" ] && [ -n "$tree" ] || die "GitHub's answer for $ref names no commit and tree"

# The files at that commit, as one archive.
printf '{"api":"github","operation":"repos_download-tarball-archive","args":{%s,"ref":"%s"}}' \
  "$where" "$commit" > "$work/ask.json"
ask "$work/ask.json" /v1/raw "$work/snapshot.tar.gz" \
  || die "the archive could not be downloaded${status:+ (HTTP $status)}: $(head -c 400 "$work/snapshot.tar.gz")"
mkdir "$work/unpacked"
tar -xzf "$work/snapshot.tar.gz" -C "$work/unpacked" || die "the archive could not be unpacked"
# GitHub puts everything under one folder named after the repository and the commit.
top=$(ls -A "$work/unpacked")
[ "$(printf '%s\n' "$top" | wc -l)" -eq 1 ] \
  || die "the archive does not have the one folder that was expected"
(cd "$work/unpacked/$top" && tar -cf - .) | (cd "$dir" && tar -xf -)
rm -rf "${work:?}/unpacked"
rm -f "${work:?}/snapshot.tar.gz" "${work:?}/ask.json" "${work:?}/commit.json" "${work:?}"/*.heads

# What was there: every file's hash, to tell later what changed.
(cd "$dir" && find . -type f ! -path './.librarian/*' | sort | while IFS= read -r f; do
  sha256sum "$f"
done) > "$work/manifest"
printf 'owner=%s\nrepo=%s\nref=%s\ncommit=%s\ntree=%s\n' \
  "$owner" "$repo" "$ref" "$commit" "$tree" > "$work/base"
echo "$owner/$repo at $ref (commit $commit) is in $dir: $(wc -l < "$work/manifest" | tr -d ' ') files"
