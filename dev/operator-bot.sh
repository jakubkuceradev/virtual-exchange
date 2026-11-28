#!/bin/sh
# Start or stop an operator bot on the `operators` engine, local stack only,
# until operator bots are managed in the website registry.
#
#   sh dev/operator-bot.sh start <account_id> <strategy.py> [bot_run_id]
#   sh dev/operator-bot.sh stop <bot_run_id>
#
# The run ID defaults to "op-<account_id>"; the bot trades INSTRUMENT_ID
# (default QCX-EUR). Writes the command as the backend's Redis user, exactly
# as the website backend would.
set -eu

dc="docker compose -f compose.yaml -f compose.dev.yaml --profile bots"
case "${1:-}" in
start)
    account=$2 strategy=$3 run_id=${4:-op-$2} instrument=${INSTRUMENT_ID:-QCX-EUR}
    command=$(uv run -q --project bot-runner --locked python - "$run_id" "$account" "$strategy" "$instrument" <<'PY'
import json, pathlib, sys
run_id, account, path, instrument = sys.argv[1:]
source = pathlib.Path(path).read_text(encoding="utf-8")
print(json.dumps({"type": "start", "bot_run_id": run_id, "account_id": account,
                  "instrument_id": instrument,
                  "strategy": {"id": pathlib.Path(path).stem, "name": pathlib.Path(path).stem,
                               "source": source}}))
PY
)
    ;;
stop)
    run_id=$2
    command="{\"type\": \"stop\", \"bot_run_id\": \"$run_id\"}"
    ;;
*)
    echo "usage: $0 start <account_id> <strategy.py> [bot_run_id] | stop <bot_run_id>" >&2
    exit 2
    ;;
esac
printf '%s' "$command" | $dc exec -T redis redis-cli --user backend \
    --pass "$(cat .secrets/redis-backend-password)" --no-auth-warning \
    -x XADD bot-runner:operators:commands '*' command
echo "sent $1 for $run_id"
