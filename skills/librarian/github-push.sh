#!/bin/sh
# github-push.sh DIR BRANCH MESSAGE [new]
#
# Send what changed in DIR since github-snapshot.sh put it there, as one commit on BRANCH,
# through librarian. With "new" as the fourth word the branch is created; without it, it
# has to be where the snapshot was taken, and is moved forward (never by force).
#
# The files go to librarian as they are (an upload each), and the plan that names them is
# sent from here: nobody types a file or an id. What comes back is librarian's answer to
# the plan: usually "pending_approval" and the id to ask `write_status` about.
#
# Every regular file under DIR that was added, changed or deleted is sent, so build
# elsewhere. More than LIBRARIAN_PUSH_MAX_FILES (100) such files are taken for a mistake
# and not sent. A symbolic link, and a change of a file's mode alone, are left as they are.
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 3 ] || { [ $# -eq 4 ] && [ "$4" = new ]; } \
  || die "usage: github-push.sh DIR BRANCH MESSAGE [new]"
dir=$1 branch=$2 message=$3 kind=${4:-move}
[ -f "$dir/.librarian/base" ] && [ -f "$dir/.librarian/manifest" ] \
  || die "$dir was not made by github-snapshot.sh"
cd "$dir"
w=.librarian
owner=$(sed -n 's/^owner=//p' $w/base) repo=$(sed -n 's/^repo=//p' $w/base)
commit=$(sed -n 's/^commit=//p' $w/base) tree=$(sed -n 's/^tree=//p' $w/base)
where=$(printf '"owner":%s,"repo":%s' "$(json "$owner")" "$(json "$repo")")
newline='
'
[ -z "$(find . ! -path "./$w/*" \( -name "*$newline*" -o -name '*\\*' \) | head -n 1)" ] \
  || die "a file name with a line break or a backslash in it cannot be sent"

# What is there now against what was there: a line for each file, its hash and its name.
find . -type f ! -path "./$w/*" | sort > $w/now
while IFS= read -r f; do sha256sum "$f"; done < $w/now > $w/sums
sed 's/^[0-9a-f]*  //' $w/manifest > $w/then
# added or changed: a line of now's that was not there; deleted: a name that is not here
awk -v first=$w/manifest 'FILENAME == first { was[$0] = 1; next } !($0 in was)' \
  $w/manifest $w/sums > $w/changed
awk -v first=$w/now 'FILENAME == first { is[$0] = 1; next } !($0 in is)' \
  $w/now $w/then > $w/gone
files=$(($(wc -l < $w/changed) + $(wc -l < $w/gone)))
[ "$files" -gt 0 ] || die "nothing changed in $dir since the snapshot"
most=${LIBRARIAN_PUSH_MAX_FILES:-100}
[ "$files" -le "$most" ] \
  || die "$files files changed, more than $most: is a build's output in $dir? (LIBRARIAN_PUSH_MAX_FILES raises this)"

: > $w/entries
: > $w/blobs
blobs=0
while IFS= read -r line; do
  f=${line#*  }
  path=${f#./}
  upload "$f" $w/answer \
    || die "$path could not be uploaded${status:+ (HTTP $status)}: $(head -c 400 $w/answer)"
  id=$(told X-Librarian-Upload)
  case $id in
    '' | *[!0-9a-f]*) die "librarian did not say what it kept $path as" ;;
  esac
  sum=${line%% *}
  mode=100644
  [ ! -x "$f" ] || mode=100755
  if [ "$(told X-Librarian-Text)" = true ]; then
    printf '{"path":%s,"mode":"%s","type":"blob","content":{"$upload":"%s","sha256":"%s"}},' \
      "$(json "$path")" "$mode" "$id" "$sum" >> $w/entries
  else # not text: a blob of its own, base64, which the tree then names
    blobs=$((blobs + 1))
    printf '{"id":"blob%s","operation":"git_create-blob","args":{%s},"body":{"content":{"$upload":"%s","as":"base64","sha256":"%s"},"encoding":"base64"}},' \
      "$blobs" "$where" "$id" "$sum" >> $w/blobs
    printf '{"path":%s,"mode":"%s","type":"blob","sha":{"$from":"blob%s.sha"}},' \
      "$(json "$path")" "$mode" "$blobs" >> $w/entries
  fi
done < $w/changed
while IFS= read -r f; do
  printf '{"path":%s,"mode":"100644","type":"blob","sha":null},' "$(json "${f#./}")" >> $w/entries
done < $w/gone
[ "$blobs" -le 17 ] \
  || die "$blobs of the files are not text; one plan takes 17 of them: send them in several pushes"

if [ "$kind" = new ]; then
  last=$(printf '{"id":"branch","operation":"git_create-ref","args":{%s},"body":{"ref":%s,"sha":{"$from":"commit.sha"}}}' \
    "$where" "$(json "refs/heads/$branch")")
else
  last=$(printf '{"id":"branch","operation":"git_update-ref","args":{%s,"ref":%s},"body":{"sha":{"$from":"commit.sha"},"force":false}}' \
    "$where" "$(json "heads/$branch")")
fi
{
  printf '{"api":"github","reason":%s,"steps":[' "$(json "$message")"
  cat $w/blobs
  printf '{"id":"tree","operation":"git_create-tree","args":{%s},"body":{"base_tree":"%s","tree":[' \
    "$where" "$tree"
  tr -d '\n' < $w/entries | sed 's/,$//'
  printf ']}},{"id":"commit","operation":"git_create-commit","args":{%s},"body":{"message":%s,"tree":{"$from":"tree.sha"},"parents":["%s"]}},' \
    "$where" "$(json "$message")" "$commit"
  printf '%s]}' "$last"
} > $w/plan.json

ask $w/plan.json /v1/plan $w/answer \
  || die "the plan was not taken${status:+ (HTTP $status)}: $(head -c 600 $w/answer)"
outcome=$(told X-Librarian-Status) approval=$(told X-Librarian-Approval)
echo "$files files sent as one plan for $owner/$repo, branch $branch: $outcome${approval:+ (approval $approval)}"
[ "$outcome" != pending_approval ] \
  || echo "A person has been asked. Ask write_status about approval $approval; do not send the push again."
