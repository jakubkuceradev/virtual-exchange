#!/bin/sh
# Build the ACL from the password files, then start Redis as the redis user.
#
# Writing a command stream amounts to running code (start commands carry the
# strategy source), so every role gets only what it needs:
#   backend         writes bot-runner:*:commands, reads bot-runner:status
#   engine-default  reads bot-runner:default:commands, writes bot-runner:status
#   engine-operators  same for bot-runner:operators:commands; also reads the
#                   Hyperliquid streams its bots follow
#   data            appends to the Hyperliquid streams (hyperliquid_*)
#   launcher        reads and appends to bot-runner:operators:commands only
#                   (starts the operator fleet; see bot-runner launch)
#   health          PING only, for the container health check
#   default         disabled
# Only SHA-256 digests of the passwords are written, to a private file.
set -eu

SECRETS_DIR=${SECRETS_DIR:-/run/secrets}
ACL_FILE=${ACL_FILE:-/tmp/users.acl}

digest() {
    file="$SECRETS_DIR/$1"
    password=$(tr -d '\r\n' < "$file")
    if [ -z "$password" ]; then
        echo "start.sh: $file is empty" >&2
        exit 1
    fi
    printf '%s' "$password" | sha256sum | cut -d' ' -f1
}

backend=$(digest redis-backend-password)
engine=$(digest redis-engine-password)
operators=$(digest redis-operators-password)
data=$(digest redis-data-password)
launcher=$(digest redis-launcher-password)

umask 077
# A restart finds the previous run's file, owned by redis, in sticky /tmp;
# with fs.protected_regular=2 even root may not reopen it, only replace it.
rm -f "$ACL_FILE"
cat > "$ACL_FILE" <<EOF
user default off
user backend on #$backend resetchannels -@all +ping +client|setinfo +xadd +xread +xrange +xrevrange %W~bot-runner:*:commands %R~bot-runner:status
user engine-default on #$engine resetchannels -@all +ping +client|setinfo +xadd +xread %R~bot-runner:default:commands %W~bot-runner:status
user engine-operators on #$operators resetchannels -@all +ping +client|setinfo +xadd +xread +xrevrange %R~bot-runner:operators:commands %W~bot-runner:status %R~hyperliquid_*
user data on #$data resetchannels -@all +ping +client|setinfo +xadd %W~hyperliquid_*
user launcher on #$launcher resetchannels -@all +ping +client|setinfo +xadd +xrange %RW~bot-runner:operators:commands
user health on nopass resetchannels -@all +ping
EOF

if [ "${ACL_ONLY:-}" = 1 ]; then
    exit 0  # for checking the generated file without starting Redis
fi
chown redis:redis "$ACL_FILE"
# The image's entrypoint fixes /data ownership and drops to the redis user.
exec docker-entrypoint.sh redis-server /usr/local/etc/redis/redis.conf \
    --aclfile "$ACL_FILE"
