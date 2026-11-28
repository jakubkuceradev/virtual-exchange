#!/bin/sh
# Create local development secrets for the `bots` Compose profile, once.
# Existing files are kept. Run from the repository root.
#
# The files are world-readable because Compose bind-mounts them and the
# containers read them as other users (redis, UID 10001). That is acceptable
# on a developer machine only; a real deployment provides its own secrets.
set -eu

mkdir -p .secrets/bot-tokens
for name in redis-backend-password redis-engine-password; do
    file=".secrets/$name"
    if [ ! -s "$file" ]; then
        head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$file"
        echo "created $file"
    fi
    chmod 644 "$file"
done
echo "Put one exchange token per bot account in .secrets/bot-tokens/<account_id>"
echo "(readable by UID 10001), then: docker compose --profile bots up --build"
