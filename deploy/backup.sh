#!/bin/sh
# Daily backup (cron: 0 3 * * * /opt/soroka/deploy/backup.sh). Keeps 14 days.
# Restore: see README "Backup & restore". Test the restore regularly.
#
# Files are kept as snapshot folders (files-<ts>/), not tarballs: each one is a full copy of the files volume, but a
# file unchanged since the previous snapshot is a hard link to it, so only changed files take new space. (A full
# tarball every night was the whole volume each time: 14 copies did not fit on the disk.)
set -eu
cd "$(dirname "$0")/.."
DEST=${BACKUP_DIR:-/var/backups/soroka}
TS=$(date +%Y%m%d-%H%M%S)
umask 077   # backups hold every document and the DB: root-only
mkdir -p "$DEST"
chmod 700 "$DEST"
command -v rsync >/dev/null || { echo "backup failed: rsync is not installed (apt-get install rsync)"; exit 1; }

docker compose exec -T db pg_dump -U soroka -Fc soroka > "$DEST/db-$TS.dump"

FILES=$(docker volume inspect -f '{{.Mountpoint}}' soroka_files)
PREV=$(find "$DEST" -mindepth 1 -maxdepth 1 -type d -name 'files-*' | sort | tail -n 1)
# written under a temporary name first: an interrupted run never looks like a complete snapshot
rsync -a --delete ${PREV:+--link-dest="$PREV"} "$FILES/" "$DEST/.files-$TS.partial/"
mv "$DEST/.files-$TS.partial" "$DEST/files-$TS"
touch "$DEST/files-$TS"   # rsync -a gave it the volume's own (old) time: retention goes by when it was made

docker run --rm -v soroka_wa_auth:/data:ro -v "$DEST":/out alpine tar czf "/out/wa-auth-$TS.tgz" -C /data .
chmod 600 "$DEST"/db-"$TS".dump "$DEST"/wa-auth-"$TS".tgz   # the tar container writes as root with its own umask

find "$DEST" -mindepth 1 -maxdepth 1 -mtime +14 \( -type f -o -type d -name 'files-*' \) -exec rm -rf {} +
find "$DEST" -mindepth 1 -maxdepth 1 -type d -name '.files-*.partial' ! -name ".files-$TS.partial" -exec rm -rf {} +
echo "backup ok: $DEST/*-$TS*"

# Off-site copy (optional): BACKUP_REMOTE in the environment or in .env, an rsync target such as
# backup@nas.example:/srv/soroka (key-based ssh login for root). The backups above share the server's disk: a lost
# disk or a wiped server takes them too. -H keeps the snapshots' hard links, so the copy is as small as here.
# The copy holds every document unencrypted: put it on an encrypted disk at the other end.
REMOTE=${BACKUP_REMOTE:-$(sed -n 's/^BACKUP_REMOTE=//p' .env 2>/dev/null | tail -n 1)}
if [ -n "$REMOTE" ]; then
  rsync -aH --delete --exclude '.files-*.partial' -e "ssh -o BatchMode=yes" "$DEST/" "$REMOTE/" \
    && echo "off-site copy ok: $REMOTE" \
    || { echo "off-site copy FAILED: $REMOTE"; exit 1; }
fi
