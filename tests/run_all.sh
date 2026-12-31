#!/bin/bash
# Runs every test, 16 at a time (about a minute). Nothing leaves this machine.
cd "$(dirname "$0")/.." || exit 1
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT; export PYTHONDONTWRITEBYTECODE=1 T
one() {
  if timeout 90 python3 "tests/$1.py" "$2" >"$T/$1.$2" 2>&1; then echo "ok   $1 $2"
  else echo "FAIL $1 $2"; tail -25 "$T/$1.$2"; touch "$T/failed"; fi
}
export -f one
files=("$@"); [ $# -gt 0 ] || files=($(cd tests && ls test_*.py | sed 's/\.py$//'))
[ -e "${SW100_LMS_DIR:-/tmp/sw100-revival-lms}/ip" ] || { files=("${files[@]/test_lyrion/}"); echo "skipped: test_lyrion (first: bash tests/lyrion_server.sh start)"; }
for f in "${files[@]}"; do
  [ -n "$f" ] && awk -v f="$f" '/^class /{split($2,a,/[(:]/); c=a[1]} /^    def test_/{split($2,b,"("); print f, c "." b[1]}' "tests/$f.py"
done | xargs -P 16 -L 1 bash -c 'one "$1" "$2"' _
[ ! -e "$T/failed" ] && echo "ALL PASSED"
