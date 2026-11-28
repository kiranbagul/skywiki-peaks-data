#!/usr/bin/env bash
# Publish the contents of site/ (or $1) as a fresh orphan gh-pages branch.
#
# Only gh-pages is force-pushed; main is never touched.
# Env:
#   PUBLISH_URL      push URL (default: the ssh-over-443 URL of kiranbagul/skywiki-peaks-data)
#   GIT_USER_NAME / GIT_USER_EMAIL   commit identity
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SITE="${1:-$ROOT/site}"
URL="${PUBLISH_URL:-ssh://git@ssh.github.com:443/kiranbagul/skywiki-peaks-data.git}"

if [ ! -f "$SITE/index.json" ] || [ ! -f "$SITE/index.html" ]; then
  echo "error: $SITE must contain index.json and index.html" >&2
  exit 1
fi
if [ ! -d "$SITE/v1/tiles" ]; then
  echo "error: $SITE/v1/tiles is missing" >&2
  exit 1
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cp -R "$SITE"/. "$TMP"/
rm -rf "$TMP/.git"
touch "$TMP/.nojekyll"
find "$TMP" -name '*.tmp' -delete

cd "$TMP"
git init -q -b gh-pages
git -c user.name="${GIT_USER_NAME:-skywiki-peaks-data}" \
    -c user.email="${GIT_USER_EMAIL:-noreply@users.noreply.github.com}" \
    add -A
git -c user.name="${GIT_USER_NAME:-skywiki-peaks-data}" \
    -c user.email="${GIT_USER_EMAIL:-noreply@users.noreply.github.com}" \
    commit -q -m "Publish tiles $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "pushing $(git ls-files | wc -l | tr -d ' ') files to gh-pages"
git push --force "$URL" gh-pages
echo "published"
