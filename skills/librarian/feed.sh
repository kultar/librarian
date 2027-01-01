#!/bin/sh
# feed.sh API
#
# Ask librarian for a feed of one API, for code that runs elsewhere, holds no key and has
# to ask that API many things: a package manager in a sandbox, which reads a registry's
# index and then each package. Whoever holds the feed's address makes the API's reads
# through it, for some minutes:
#
#   <feed>/<a path of the API>      in place of      <the API's own address>/<that path>
#
# API is the id the API has at librarian (`search` and `describe` give it). Prints the
# feed's address, the API's own address that it stands in for, and until when it is good:
#
#   feed.sh github-nuget
set -eu
. "$(dirname "$0")/lib.sh"
[ $# -eq 1 ] && [ -n "$1" ] || die "usage: feed.sh API"
case "$1" in *[!A-Za-z0-9._-]*) die "API is the API's id at librarian: letters, digits, dots and dashes" ;; esac
asked=$(mktemp) out=$(mktemp)
printf '{"api":"%s"}' "$1" > "$asked"
ask "$asked" /v1/feeds "$out" || {
  why=$(head -c 400 "$out")
  rm -f "$asked" "$out" "$out.heads"
  die "no feed was opened${status:+ (HTTP $status)}: $why"
}
feed=$(told X-Librarian-Feed) until=$(told X-Librarian-Feed-Until) stands=$(told X-Librarian-Feed-For)
rm -f "$asked" "$out" "$out.heads"
[ -n "$feed" ] || die "librarian did not say what the feed's address is"
echo "$feed"
echo "in place of $stands"
echo "good until $until"
