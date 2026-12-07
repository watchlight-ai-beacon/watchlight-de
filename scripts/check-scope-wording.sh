#!/usr/bin/env bash
# No page may say that a delegated scope is not checked when a call is
# authorized: a delegated governor checks every call against its scope before
# the policy (docs/using-the-governor.md, "A delegated governor checks its
# scope").
#
#   scripts/check-scope-wording.sh            # docs/, examples/ and llms.txt
#   scripts/check-scope-wording.sh PATH...    # the given files or directories
#
# Each file is read with its line breaks, comment markers (#, //, *, >),
# backticks and underscores folded into single spaces, so a phrase wrapped
# across lines or comment lines, or split by code spans, is still found.
# Prints each file that holds a phrase and exits 1; exits 0 when there is none;
# exits 2 when a path is missing or cannot be listed or read (fail closed).
# tests/test_scope_wording_check.py proves it fails on
# tests/fixtures/scope-wording/ and on a large generated page.
#
# The folded text is handed to grep as a here-string, never through a pipe: a
# `grep -q` that matches early closes the pipe, the writer dies of SIGPIPE, and
# under `pipefail` that turns a match into a "not found".
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"

# Extended regular expressions, matched case-insensitively; `authori[sz]`
# takes the British spelling too.
PHRASES=(
  "never when a call is authori[sz]ed"
  "not consulted at authori[sz]e"
  "not consulted when a call is authori[sz]"
  "never at authori[sz]"
  "checked at delegate"
)

if [ "$#" -eq 0 ]; then
  set -- "$repo/docs" "$repo/examples" "$repo/llms.txt"
fi

for path in "$@"; do
  if [ ! -e "$path" ]; then
    echo "scope wording: ERROR — $path does not exist" >&2
    exit 2
  fi
done

# The file list is small (names only); it is kept in a private temporary file so
# find's own exit status can be checked before anything is read.
list="$(mktemp "${TMPDIR:-/tmp}/scope-wording.XXXXXX")" || {
  echo "scope wording: ERROR — cannot create a temporary file" >&2
  exit 2
}
trap 'rm -f "$list"' EXIT

if ! find "$@" -type f \( -name '*.md' -o -name '*.txt' -o -name '*.py' -o -name '*.mjs' -o -name '*.js' -o -name '*.ts' \) \
       -not -path '*/node_modules/*' -print0 > "$list"; then
  echo "scope wording: ERROR — cannot list $*" >&2
  exit 2
fi

found=0
while IFS= read -r -d '' file; do
  if ! folded="$(LC_ALL=C tr -s '\n\r\t#/*>`_' ' ' < "$file" | LC_ALL=C tr -s ' ')"; then
    echo "scope wording: ERROR — cannot read $file" >&2
    exit 2
  fi
  for phrase in "${PHRASES[@]}"; do
    if grep -qiE -- "$phrase" <<<"$folded"; then
      echo "scope wording: $file says \"$phrase\"" >&2
      found=1
    fi
  done
done < "$list"

if [ "$found" -ne 0 ]; then
  echo "scope wording: FAILED — a delegated governor checks its calls against its scope; say so" >&2
  exit 1
fi
echo "scope wording: OK"
