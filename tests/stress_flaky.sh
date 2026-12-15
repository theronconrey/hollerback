#!/bin/sh
# G8.9: run the once-flaky permission test RUNS times in a row while BUSY
# busy loops load the CPU. Exits non-zero on the first failure.
#   sh tests/stress_flaky.sh            (from the repository root)
#   RUNS=50 BUSY=8 sh tests/stress_flaky.sh
set -u

TEST="tests/test_agent_permissions.py::test_acp_permission_timeout_and_cancel_cancel_answers_cancelled"
RUNS=${RUNS:-30}
BUSY=${BUSY:-4}

cd "$(dirname "$0")/.." || exit 2

pids=""
stop_load() {
    for p in $pids; do
        kill "$p" 2>/dev/null
    done
    pids=""
}
trap stop_load EXIT
trap 'stop_load; exit 130' INT TERM HUP

i=0
while [ "$i" -lt "$BUSY" ]; do
    sh -c 'while :; do :; done' &
    pids="$pids $!"
    i=$((i + 1))
done

uv sync -q >/dev/null 2>&1  # not part of the timing

n=1
while [ "$n" -le "$RUNS" ]; do
    if ! out=$(uv run pytest -q -p no:cacheprovider "$TEST" 2>&1); then
        printf '%s\n' "$out"
        echo "stress_flaky: run $n of $RUNS FAILED (with $BUSY busy loops)" >&2
        exit 1
    fi
    n=$((n + 1))
done
echo "stress_flaky: $RUNS of $RUNS passed with $BUSY busy loops"
