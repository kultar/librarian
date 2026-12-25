# Shared by the scripts beside it: how they reach librarian. POSIX sh; busybox is enough.
#
#   LIBRARIAN_URL   where librarian's tools are served, e.g. http://librarian.librarian:8080
#   LIBRARIAN_KEY   the agent's key, where agents have keys. Leave it unset where the
#                   platform attaches the agent's identity itself (Agent Substrate): its
#                   gateway puts the agent's token in place of the header sent here.

: "${LIBRARIAN_URL:?set LIBRARIAN_URL to where librarian is served}"
LIBRARIAN_URL=${LIBRARIAN_URL%/}

die() {
  echo "librarian: $*" >&2
  exit 1
}

for tool in wget tar sha256sum base64 sed grep awk tr find sort mktemp; do
  command -v "$tool" > /dev/null 2>&1 || die "this needs $tool, which is not here"
done
wget --help 2>&1 | grep -q -e '--post-file' \
  || die "this wget cannot send a file (--post-file): it needs busybox 1.31 or later, or GNU wget"

# ask FILE PATH OUT: send FILE to librarian (POST PATH), keep the answer's body in OUT.
# Succeeds when the answer is a success. Otherwise OUT holds the reason, and $status the
# HTTP status the answer had (empty when there was no answer). `told NAME` then gives a
# header of the answer.
#
# Every answer is asked for as HTTP 200 (?status=200) and says its real status in a
# header: busybox wget reads nothing of an answer that is not a success, and a script
# would never learn why something was refused.
ask() {
  status=
  heads=$3.heads
  case $2 in
    *\?*) url="$LIBRARIAN_URL$2&status=200" ;;
    *) url="$LIBRARIAN_URL$2?status=200" ;;
  esac
  # Without a key the header still goes out, with a word in the key's place: a platform
  # that signs an agent's requests replaces the header, and only one that is there.
  wget -q -S -O "$3" --header "Authorization: Bearer ${LIBRARIAN_KEY:-set-by-the-platform}" \
    --post-file "$1" "$url" 2> "$heads" || {
    # No answer, or one from in front of these routes (a key that was not accepted):
    # its status line, or what wget said, is all there is.
    said=$(grep '^ *HTTP/' "$heads" | tail -n 1 | tr -d '\r' | sed 's/^ *//')
    status=$(printf '%s' "$said" | sed -n 's/^HTTP[^ ]* \([0-9][0-9]*\).*/\1/p')
    if [ "$status" = 401 ]; then
      echo "librarian does not know who is asking (LIBRARIAN_KEY, where agents have keys)" > "$3"
    elif [ -n "$said" ]; then
      echo "$said" > "$3"
    else
      grep -v '^  ' "$heads" > "$3" || echo "no answer from $LIBRARIAN_URL" > "$3"
    fi
    return 1
  }
  status=$(told X-Librarian-Http-Status)
  case $status in
    2??) return 0 ;;
    *) return 1 ;;
  esac
}

# told NAME: the value of a header of the last answer (wget -S prints them, indented).
told() { grep -i "^ *$1:" "$heads" | tail -n 1 | sed -e 's/^[^:]*: *//' | tr -d '\r'; }

# upload FILE OUT: hand FILE to librarian as it is. Afterwards `told X-Librarian-Upload` is
# what a write names it by, and `told X-Librarian-Text` whether it is text.
#
# The bytes travel base64-encoded, since busybox wget sends a file as a string and stops
# at its first zero byte. What arrived is checked against the file's SHA-256.
upload() {
  base64 "$1" > "$2.b64" || return 1
  ask "$2.b64" "/v1/uploads?encoding=base64" "$2" || {
    rm -f "$2.b64"
    return 1
  }
  rm -f "$2.b64"
  sum=$(sha256sum "$1")
  [ "$(told X-Librarian-Sha256)" = "${sum%% *}" ] || {
    echo "what librarian received is not the file that was sent" > "$2"
    return 1
  }
}

# json STRING: the string as JSON text, in quotes.
tab=$(printf '\t')
cr=$(printf '\r')
json() {
  printf '"%s"' "$(printf '%s' "$1" | sed -e ':a' -e '$!N' -e '$!ba' \
    -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e "s/$tab/\\\\t/g" -e "s/$cr/\\\\r/g" -e 's/\n/\\n/g')"
}
