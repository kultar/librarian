#!/bin/sh
# download.sh REQUEST OUT
#
# Run a read through librarian and keep the API's answer in the file OUT, as the bytes it
# came in: an archive, an image, a file too large to read. REQUEST is what `execute`
# takes, as JSON:
#
#   download.sh '{"api":"github","operation":"repos_get-content","args":{"owner":"acme",
#     "repo":"payments","path":"logo.png"},"accept":"application/vnd.github.raw"}' logo.png
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 2 ] && [ -n "$2" ] || die "usage: download.sh REQUEST OUT"
asked=$(mktemp)
printf '%s' "$1" > "$asked"
ask "$asked" /v1/raw "$2" || {
  why=$(head -c 400 "$2")
  rm -f "$asked" "$2" "$2.heads"
  die "nothing was downloaded${status:+ (HTTP $status)}: $why"
}
from=$(told X-Librarian-Url)
rm -f "$asked" "$2.heads"
echo "$(wc -c < "$2" | tr -d ' ') bytes in $2${from:+, from $from}"
