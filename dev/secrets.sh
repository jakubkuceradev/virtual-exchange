#!/bin/sh
# Create local configuration for the full stack with bots (compose.dev.yaml).
# Run from the repository root; existing tokens and passwords are kept.
#
# Everything goes under .secrets/ (ignored by git). The files are
# world-readable because Compose bind-mounts them and the containers read them
# as other users (redis, UID 10001). That is acceptable on a developer machine
# only; a real deployment provides its own secrets.
set -eu
umask 022

random() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
sha256() {
    if command -v sha256sum >/dev/null; then printf %s "$1" | sha256sum
    else printf %s "$1" | shasum -a 256; fi | cut -d' ' -f1
}
keep() {
    if [ ! -s "$1" ]; then
        random > "$1"
        echo "created $1"
    fi
    chmod 644 "$1"
}

mkdir -p .secrets/exchange .secrets/bot-tokens

# Redis ACL passwords (redis/start.sh hashes them into users).
keep .secrets/redis-backend-password
keep .secrets/redis-engine-password
keep .secrets/redis-operators-password
keep .secrets/redis-data-password
keep .secrets/redis-launcher-password

# Exchange tokens: two participants, the website backend's observer, the
# operator account mm-1 for bots started by hand (dev/operator-bot.sh) and the
# operator fleet (bot-runner/fleet/operators.toml), one account per bot.
fleet=$(for i in 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15; do printf 'mm-%s tk-%s ' "$i" "$i"; done)
fleet="$fleet $(for i in 01 02 03 04 05; do printf 'qm-%s cp-%s ' "$i" "$i"; done)"
operators="mm-1 $fleet"
for name in alice bob observer $operators; do
    keep ".secrets/exchange/$name.token"
done
alice=$(cat .secrets/exchange/alice.token)
bob=$(cat .secrets/exchange/bob.token)
observer=$(cat .secrets/exchange/observer.token)

# The exchange stores only token hashes; rewritten from the tokens each run.
credentials="" funding=""
for account in $operators; do
    token=$(cat ".secrets/exchange/$account.token")
    credentials="$credentials,
  {\"token_sha256\": \"$(sha256 "$token")\", \"account_id\": \"$account\", \"permissions\": [\"read\", \"trade\"]}"
    funding="$funding,
  \"$account\": {\"funding\": \"unlimited\"}"
done
cat > .secrets/exchange/auth.json <<JSON
{"version": 1, "credentials": [
  {"token_sha256": "$(sha256 "$alice")", "account_id": "alice", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$bob")", "account_id": "bob", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$observer")", "account_id": "website", "permissions": ["observe_accounts"]}$credentials
]}
JSON

# One exchange, two EUR markets: QC-EUR traded by participants, QCX-EUR quoted
# by the operator fleet following Hyperliquid's BTC. Rewritten each run:
# allocations apply only to accounts new to the store, and the instruments and
# funding policies never change here (the store refuses either change).
cat > .secrets/exchange/trading.json <<JSON
{"version": 2, "instruments": [
  {"instrument_id": "QC-EUR", "base_asset": "QC", "quote_asset": "EUR",
   "price_increment": "0.01", "quantity_increment": "0.1"},
  {"instrument_id": "QCX-EUR", "base_asset": "QCX", "quote_asset": "EUR",
   "price_increment": "0.1", "quantity_increment": "0.001"}
], "accounts": {
  "alice": {"balances": {"EUR": "100000", "QC": "100", "QCX": "1"}},
  "bob": {"balances": {"EUR": "100000", "QC": "100", "QCX": "1"}}$funding
}}
JSON
chmod 644 .secrets/exchange/auth.json .secrets/exchange/trading.json

# Development stand-in for bot session grants: the engine trades a bot with
# its owner's token, read from bot-tokens/<account_id>.
for account in alice bob $operators; do
    cp ".secrets/exchange/$account.token" ".secrets/bot-tokens/$account"
done
chmod 644 .secrets/bot-tokens/*

echo "Sign in on http://127.0.0.1:8080 with the token in .secrets/exchange/alice.token"
echo "(or bob.token). Start the stack as described at the top of compose.dev.yaml."
