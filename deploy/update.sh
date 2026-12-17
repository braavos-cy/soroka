#!/bin/sh
# Auto-deploy: if GitHub main has a commit that isn't deployed yet, rebuild and restart production.
# Run every minute by soroka-update.timer (see deploy/install.sh). Safe to run by hand.
# Running containers keep serving until the new images are built. A commit whose build or tests failed is tried
# again after an hour (or at once with --force); a new commit on main is tried at once.
set -eu
cd "$(dirname "$0")/.."
BRANCH=${DEPLOY_BRANCH:-main}
STATE=.deployed-commit
FAILED=.failed-commit   # the commit whose build or tests failed last (its time: when)
RETRY_FAILED_MIN=60
exec 9>.deploy.lock
flock -n 9 || exit 0   # previous deploy still running

git fetch -q origin "$BRANCH"
target=$(git rev-parse "origin/$BRANCH")
if [ "${1:-}" != "--force" ]; then
  [ "$target" = "$(cat "$STATE" 2>/dev/null || true)" ] && exit 0
  # never go backwards (e.g. checkout is ahead of GitHub); use --force to deploy an older commit
  [ "$target" != "$(git rev-parse HEAD)" ] && git merge-base --is-ancestor "$target" HEAD && exit 0
  # a red main rebuilt and retested every minute: about a core of the production server, for as long as it stayed red
  [ "$target" = "$(cat "$FAILED" 2>/dev/null || true)" ] && [ -n "$(find "$FAILED" -mmin -"$RETRY_FAILED_MIN")" ] && exit 0
fi
failed() {
  echo "$target" > "$FAILED"
  echo "deploy of $(git rev-parse --short "$target") failed: tried again in $RETRY_FAILED_MIN min, on a new commit, or with --force" >&2
  exit 1
}

echo "deploying $(git log -1 --format='%h %s' "$target")"
git reset -q --hard "$target"
backend/models/ensure.sh || failed  # page models image, built only when missing (keeps torch out of every build)
reader/ensure.sh || failed          # the handwriting model (5.8 GB) in its volume, downloaded only when missing
docker compose build || failed
# the unit tests (backend/tests) in the new image: a failure stops here, production keeps running the previous
# version, and a fix pushed to main deploys by itself. No network and no .env: a test that reached for a database
# by mistake must not find production's (`compose run` joined its network, with its passwords)
docker run --rm --network none soroka-backend python -m pytest -q -p no:cacheprovider tests || failed
docker compose up -d --remove-orphans
echo "$target" > "$STATE"
rm -f "$FAILED"
docker image prune -f >/dev/null
docker builder prune -f --filter until=168h >/dev/null   # build cache not used for a week
echo "deployed $(git rev-parse --short "$target")"
