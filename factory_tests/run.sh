#!/bin/sh
# Every test class in its own process, at the same time. Usage: factory_tests/run.sh [python]
cd "$(dirname "$0")" || exit 1
PY="${1:-python3}"; OUT="$(mktemp -d)"
for c in $(grep -o '^class Test[A-Za-z]*' test_factory.py | cut -c7-); do
  ( "$PY" -W ignore -m unittest "test_factory.$c" > "$OUT/$c" 2>&1; echo $? > "$OUT/$c.code" ) &
done
wait
bad=0
for f in "$OUT"/*.code; do
  n="${f%.code}"; echo "$(basename "$n"): $(tail -1 "$n") $(grep -o 'Ran [0-9]* tests*' "$n")"
  [ "$(cat "$f")" = 0 ] || { bad=1; cat "$n"; }
done
exit $bad
