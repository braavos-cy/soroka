#!/bin/sh
# Auto-deploy: if GitHub main has a commit that isn't deployed yet, rebuild and restart production.
# Run every minute by soroka-update.timer (see deploy/install.sh). Safe to run by hand.
# Running containers keep serving until the new images are built; a failed build is retried next run.
set -eu
cd "$(dirname "$0")/.."
BRANCH=${DEPLOY_BRANCH:-main}
STATE=.deployed-commit
exec 9>.deploy.lock
flock -n 9 || exit 0   # previous deploy still running

git fetch -q origin "$BRANCH"
target=$(git rev-parse "origin/$BRANCH")
if [ "${1:-}" != "--force" ]; then
  [ "$target" = "$(cat "$STATE" 2>/dev/null || true)" ] && exit 0
  # never go backwards (e.g. checkout is ahead of GitHub); use --force to deploy an older commit
  [ "$target" != "$(git rev-parse HEAD)" ] && git merge-base --is-ancestor "$target" HEAD && exit 0
fi

echo "deploying $(git log -1 --format='%h %s' "$target")"
git reset -q --hard "$target"
backend/models/ensure.sh   # page models image, built only when missing (keeps torch out of every build)
reader/ensure.sh           # the handwriting model (5.8 GB) in its volume, downloaded only when missing
docker compose build
# the unit tests (backend/tests) in the new image: a failure stops here, production keeps running the previous
# version, and the next run (a minute later) tries again, so a fix pushed to main deploys by itself
docker compose run --rm --no-deps api python -m pytest -q -p no:cacheprovider tests
docker compose up -d --remove-orphans
echo "$target" > "$STATE"
docker image prune -f >/dev/null
docker builder prune -f --filter until=168h >/dev/null   # build cache not used for a week
echo "deployed $(git rev-parse --short "$target")"
