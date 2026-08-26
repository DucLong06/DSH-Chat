#!/usr/bin/env bash
# Back up one user's workspace and dsh home into backups/<user>-<stamp>.tgz.
#
#   ./scripts/backup.sh alice
#
# Safe to run while the container is up, but a stopped container gives a
# consistent snapshot.

set -euo pipefail

NAME="${1:?usage: backup.sh <user>}"
IMAGE="${DSH_IMAGE:-chatdsh/dsh:0.1.1-rc.2}"
OUT_DIR="${OUT_DIR:-backups}"
STAMP=$(date +%Y%m%d-%H%M%S)
ARCHIVE="$NAME-$STAMP.tgz"

for vol in "dsh-home-$NAME" "dsh-ws-$NAME"; do
    docker volume inspect "$vol" >/dev/null 2>&1 || {
        echo "no such volume: $vol" >&2
        exit 1
    }
done

mkdir -p "$OUT_DIR"

docker run --rm \
    -v "dsh-home-$NAME:/src/home:ro" \
    -v "dsh-ws-$NAME:/src/workspace:ro" \
    -v "$(cd "$OUT_DIR" && pwd):/backup" \
    --entrypoint sh "$IMAGE" \
    -c "tar czf /backup/$ARCHIVE -C /src home workspace"

echo "$OUT_DIR/$ARCHIVE"
