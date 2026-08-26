#!/usr/bin/env bash
# Restore a backup made by backup.sh into a user's volumes.
#
#   ./scripts/restore.sh alice backups/alice-20260825-160000.tgz
#
# Stops the user's container first: writing under a running dsh would leave it
# reading half-replaced state.

set -euo pipefail

NAME="${1:?usage: restore.sh <user> <archive.tgz>}"
ARCHIVE="${2:?usage: restore.sh <user> <archive.tgz>}"
IMAGE="${DSH_IMAGE:-chatdsh/dsh:0.1.1-rc.2}"

[ -f "$ARCHIVE" ] || { echo "no such archive: $ARCHIVE" >&2; exit 1; }

ARCHIVE_DIR=$(cd "$(dirname "$ARCHIVE")" && pwd)
ARCHIVE_FILE=$(basename "$ARCHIVE")

was_running=no
if [ "$(docker inspect -f '{{.State.Status}}' "dsh-$NAME" 2>/dev/null)" = "running" ]; then
    was_running=yes
    docker stop "dsh-$NAME" >/dev/null
fi

docker run --rm \
    -v "dsh-home-$NAME:/dst/home" \
    -v "dsh-ws-$NAME:/dst/workspace" \
    -v "$ARCHIVE_DIR:/backup:ro" \
    --entrypoint sh "$IMAGE" \
    -c "tar xzf /backup/$ARCHIVE_FILE -C /dst"

echo "restored $ARCHIVE into dsh-home-$NAME and dsh-ws-$NAME"

if [ "$was_running" = yes ]; then
    docker start "dsh-$NAME" >/dev/null
    echo "restarted dsh-$NAME"
fi
