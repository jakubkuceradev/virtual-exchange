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

mkdir -p .secrets/exchange .secrets/exchange-btc .secrets/bot-tokens

# Redis ACL passwords (redis/start.sh hashes them into users).
keep .secrets/redis-backend-password
keep .secrets/redis-engine-password
keep .secrets/redis-operators-password
keep .secrets/redis-data-password

# Exchange tokens: two participants and the website backend's observer.
for name in alice bob observer; do
    keep ".secrets/exchange/$name.token"
done
keep .secrets/exchange-btc/mm-1.token
alice=$(cat .secrets/exchange/alice.token)
bob=$(cat .secrets/exchange/bob.token)
observer=$(cat .secrets/exchange/observer.token)
operator=$(cat .secrets/exchange-btc/mm-1.token)

# The exchange stores only token hashes; rewritten from the tokens each run.
cat > .secrets/exchange/auth.json <<JSON
{"version": 1, "credentials": [
  {"token_sha256": "$(sha256 "$alice")", "account_id": "alice", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$bob")", "account_id": "bob", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$observer")", "account_id": "website", "permissions": ["observe_accounts"]}
]}
JSON

# Created once: a store refuses a changed instrument or funding policy.
if [ ! -s .secrets/exchange/trading.json ]; then
    cat > .secrets/exchange/trading.json <<JSON
{"version": 1,
 "instrument": {"instrument_id": "QC-EUR", "base_asset": "QC", "quote_asset": "EUR",
                "price_increment": "0.01", "quantity_increment": "0.1"},
 "accounts": {"alice": {"cash": "10000", "asset": "100"},
              "bob": {"cash": "10000", "asset": "100"}}}
JSON
    echo "created .secrets/exchange/trading.json"
fi
chmod 644 .secrets/exchange/auth.json .secrets/exchange/trading.json

# The BTC-SIM exchange: the same participants (same tokens) and an operator
# market maker, mm-1, with unlimited funding.
cat > .secrets/exchange-btc/auth.json <<JSON
{"version": 1, "credentials": [
  {"token_sha256": "$(sha256 "$alice")", "account_id": "alice", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$bob")", "account_id": "bob", "permissions": ["read", "trade"]},
  {"token_sha256": "$(sha256 "$observer")", "account_id": "website", "permissions": ["observe_accounts"]},
  {"token_sha256": "$(sha256 "$operator")", "account_id": "mm-1", "permissions": ["read", "trade"]}
]}
JSON
if [ ! -s .secrets/exchange-btc/trading.json ]; then
    cat > .secrets/exchange-btc/trading.json <<JSON
{"version": 1,
 "instrument": {"instrument_id": "BTC-SIM", "base_asset": "BTC", "quote_asset": "USD",
                "price_increment": "0.1", "quantity_increment": "0.001"},
 "accounts": {"alice": {"cash": "100000", "asset": "1"},
              "bob": {"cash": "100000", "asset": "1"},
              "mm-1": {"cash": "0", "asset": "0", "funding": "unlimited"}}}
JSON
    echo "created .secrets/exchange-btc/trading.json"
fi
chmod 644 .secrets/exchange-btc/auth.json .secrets/exchange-btc/trading.json

# Development stand-in for bot session grants: the engine trades a bot with
# its owner's token, read from bot-tokens/<account_id>.
cp .secrets/exchange/alice.token .secrets/bot-tokens/alice
cp .secrets/exchange/bob.token .secrets/bot-tokens/bob
cp .secrets/exchange-btc/mm-1.token .secrets/bot-tokens/mm-1
chmod 644 .secrets/bot-tokens/*

echo "Sign in on http://127.0.0.1:8080 with the token in .secrets/exchange/alice.token"
echo "(or bob.token). Start the stack as described at the top of compose.dev.yaml."
