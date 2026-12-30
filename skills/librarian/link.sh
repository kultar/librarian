#!/bin/sh
# link.sh REQUEST
#
# Ask librarian for a link to one read, for code that runs elsewhere and holds no key (a
# sandbox that runs what nobody has reviewed). Whoever holds the link collects the API's
# answer, as the bytes it came in, once and within minutes:
#
#   wget -q -O FILE "<link>"
#
# REQUEST is what `execute` takes, as JSON. Prints the link, and until when it is good:
#
#   link.sh '{"api":"github","operation":"repos_download-tarball-archive","args":{
#     "owner":"acme","repo":"payments","ref":"4f2a..."}}'
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 1 ] && [ -n "$1" ] || die "usage: link.sh REQUEST"
asked=$(mktemp) out=$(mktemp)
printf '%s' "$1" > "$asked"
ask "$asked" /v1/links "$out" || {
  why=$(head -c 400 "$out")
  rm -f "$asked" "$out" "$out.heads"
  die "no link was made${status:+ (HTTP $status)}: $why"
}
link=$(told X-Librarian-Link) until=$(told X-Librarian-Link-Until)
rm -f "$asked" "$out" "$out.heads"
[ -n "$link" ] || die "librarian did not say what the link is"
echo "$link"
echo "good for one collection until $until"
