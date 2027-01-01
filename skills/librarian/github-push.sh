#!/bin/sh
# github-push.sh DIR BRANCH MESSAGE [new] [--open-pull-request TITLE [--base BRANCH] [--draft]]
#                [--update-pull-request NUMBER] [--body FILE] [--then FILE]
#
# Send what changed in DIR since github-snapshot.sh put it there, as one commit on BRANCH,
# through librarian. With "new" as the fourth word the branch is created; without it, it
# has to be where the snapshot was taken, and is moved forward (never by force).
#
# The files go to librarian as they are (an upload each), and the plan that names them is
# sent from here: nobody types a file or an id. What comes back is librarian's answer to
# the plan: usually "pending_approval" and the id to ask `write_status` about.
#
# The same plan can carry the pull request, so that a person approves the push and what
# belongs to it together, once:
#
#   --open-pull-request TITLE     open a pull request for BRANCH. --body FILE is its text.
#                                 --base BRANCH is the branch it is for: left out, the
#                                 one the snapshot was taken at, when that was a branch.
#                                 --draft opens it as a draft.
#   --update-pull-request NUMBER  put --body FILE in place of that pull request's text.
#   --then FILE                   more steps, made after all of the above. FILE holds
#                                 them as a JSON list, each as `write_plan` takes a
#                                 step: an answer to a review comment, a label.
#
# Keep FILE outside DIR: everything in DIR is the repository's.
#
# Every regular file under DIR that was added, changed or deleted is sent, so build
# elsewhere. More than LIBRARIAN_PUSH_MAX_FILES (100) such files are taken for a mistake
# and not sent. A symbolic link, and a change of a file's mode alone, are left as they are.
set -eu
. "$(dirname "$0")/lib.sh"
usage='usage: github-push.sh DIR BRANCH MESSAGE [new] [--open-pull-request TITLE [--base BRANCH] [--draft]] [--update-pull-request NUMBER] [--body FILE] [--then FILE]'
[ $# -ge 3 ] || die "$usage"
dir=$1 branch=$2 message=$3 kind=move
shift 3
if [ "${1:-}" = new ]; then
  kind=new
  shift
fi
title='' number='' body='' base='' draft=false more=''
while [ $# -gt 0 ]; do
  case $1 in
    --draft)
      draft=true
      shift
      continue
      ;;
    --open-pull-request | --update-pull-request | --body | --base | --then)
      [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value. $usage"
      ;;
    *) die "\"$1\" is not something this takes. $usage" ;;
  esac
  case $1 in
    --open-pull-request) title=$2 ;;
    --update-pull-request) number=$2 ;;
    --body) body=$2 ;;
    --base) base=$2 ;;
    --then) more=$2 ;;
  esac
  shift 2
done
[ -z "$title" ] || [ -z "$number" ] \
  || die "a push opens a pull request or brings one up to date, not both"
case $number in *[!0-9]*) die "--update-pull-request takes the pull request's number" ;; esac
if [ -n "$number" ]; then
  [ -n "$body" ] || die "--update-pull-request puts a new text in the pull request's place: give it with --body FILE"
  [ -z "$base" ] && [ "$draft" = false ] || die "--base and --draft are for a pull request that is opened"
elif [ -z "$title" ]; then
  [ -z "$body$base" ] && [ "$draft" = false ] \
    || die "--body, --base and --draft go with --open-pull-request or --update-pull-request"
fi
# A file named from where the script was called is found from there.
case $body in '' | /*) ;; *) body=$PWD/$body ;; esac
case $more in '' | /*) ;; *) more=$PWD/$more ;; esac
[ -z "$body" ] || [ -f "$body" ] || die "--body $body is not a file"
[ -z "$more" ] || [ -f "$more" ] || die "--then $more is not a file"
[ -f "$dir/.librarian/base" ] && [ -f "$dir/.librarian/manifest" ] \
  || die "$dir was not made by github-snapshot.sh"
cd "$dir"
here=$(pwd)
for given in "$body" "$more"; do
  case $given in
    "$here"/*) die "$given is in $dir, where every file is the repository's and would be sent: keep it elsewhere" ;;
  esac
done
w=.librarian
owner=$(sed -n 's/^owner=//p' $w/base) repo=$(sed -n 's/^repo=//p' $w/base)
commit=$(sed -n 's/^commit=//p' $w/base) tree=$(sed -n 's/^tree=//p' $w/base)
where=$(printf '"owner":%s,"repo":%s' "$(json "$owner")" "$(json "$repo")")
if [ -n "$title" ] && [ -z "$base" ]; then
  # The branch a new pull request is for: where the snapshot was taken, when that names
  # a branch. A commit's id names none, and BRANCH itself cannot be its own base.
  base=$(sed -n 's/^ref=//p' $w/base)
  base=${base#refs/}
  base=${base#heads/}
  commitlike=no
  case $base in *[!0-9a-f]*) ;; *) [ ${#base} -lt 7 ] || [ ${#base} -gt 40 ] || commitlike=yes ;; esac
  [ -n "$base" ] && [ "$base" != "$branch" ] && [ "$commitlike" = no ] \
    || die "say which branch the pull request is for: --base BRANCH (the snapshot was not taken at one it can be for)"
fi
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
# The pull request, after the branch: opened for it, or its text brought up to date.
pull='' with=''
if [ -n "$title" ]; then
  text=''
  [ -z "$body" ] || text=$(printf ',"body":%s' "$(json "$(cat "$body")")")
  pull=$(printf ',{"id":"pull","operation":"pulls_create","args":{%s},"body":{"title":%s,"head":%s,"base":%s%s,"draft":%s}}' \
    "$where" "$(json "$title")" "$(json "$branch")" "$(json "$base")" "$text" "$draft")
  with=", with a pull request for $base"
elif [ -n "$number" ]; then
  pull=$(printf ',{"id":"pull","operation":"pulls_update","args":{%s,"pull_number":%s},"body":{"body":%s}}' \
    "$where" "$number" "$(json "$(cat "$body")")")
  with=", with the text of pull request $number"
fi
# More steps, as the caller wrote them: the list's own brackets come off, the rest is
# librarian's to read and to refuse.
further=''
if [ -n "$more" ]; then
  case $(tr -d ' \t\r\n' < "$more") in
    '[]') ;;
    '['*']')
      further=,$(sed -e ':a' -e '$!N' -e '$!ba' -e 's/^[[:space:]]*\[//' -e 's/\][[:space:]]*$//' "$more")
      with="$with, and more steps"
      ;;
    *) die "--then $more does not hold a JSON list of steps: [ {...}, {...} ]" ;;
  esac
fi
{
  printf '{"api":"github","reason":%s,"steps":[' "$(json "$message")"
  cat $w/blobs
  printf '{"id":"tree","operation":"git_create-tree","args":{%s},"body":{"base_tree":"%s","tree":[' \
    "$where" "$tree"
  tr -d '\n' < $w/entries | sed 's/,$//'
  printf ']}},{"id":"commit","operation":"git_create-commit","args":{%s},"body":{"message":%s,"tree":{"$from":"tree.sha"},"parents":["%s"]}},' \
    "$where" "$(json "$message")" "$commit"
  printf '%s%s%s]}' "$last" "$pull" "$further"
} > $w/plan.json

ask $w/plan.json /v1/plan $w/answer \
  || die "the plan was not taken${status:+ (HTTP $status)}: $(head -c 600 $w/answer)"
outcome=$(told X-Librarian-Status) approval=$(told X-Librarian-Approval)
echo "$files files sent as one plan for $owner/$repo, branch $branch$with: $outcome${approval:+ (approval $approval)}"
[ "$outcome" != pending_approval ] \
  || echo "A person has been asked. Ask write_status about approval $approval; do not send the push again."
