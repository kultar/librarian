#!/bin/sh
# upload.sh FILE
#
# Hand FILE to librarian as it is, and print what a write names it by. Put that where the
# file's content goes in the body of a `write` or a `write_plan`:
#
#   upload.sh notes.md        ->  {"$upload": "3f2a..."}
#   upload.sh logo.png        ->  {"$upload": "9c1e...", "as": "base64"}
#
# The second form is for a file that is not text: it goes where the API takes base64.
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 1 ] && [ -f "$1" ] || die "usage: upload.sh FILE"
out=$(mktemp)
upload "$1" "$out" || {
  why=$(head -c 400 "$out")
  rm -f "$out" "$out.heads"
  die "$1 could not be uploaded${status:+ (HTTP $status)}: $why"
}
id=$(told X-Librarian-Upload) text=$(told X-Librarian-Text)
rm -f "$out" "$out.heads"
case $id in
  '' | *[!0-9a-f]*) die "librarian did not say what it kept $1 as" ;;
esac
if [ "$text" = true ]; then
  printf '{"$upload": "%s"}\n' "$id"
else
  printf '{"$upload": "%s", "as": "base64"}\n' "$id"
fi
