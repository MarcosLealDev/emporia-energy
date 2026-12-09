#!/bin/sh
# Build the image for Intel (NAS) and ARM, and push it to Docker Hub.
# Run from a normal Terminal window (Docker needs the macOS keychain for your login).
#
# Tags pushed: latest, the git short sha, and, when HEAD is a release tag vX.Y.Z,
# also X.Y.Z and X.Y. To release: git tag v0.2.0 && git push --tags && ./scripts/push-image.sh
set -e
cd "$(dirname "$0")/.."
REPO="${REPO:-marcoslealdev/emporia-energy}"

if [ -n "$(git status --porcelain)" ] && [ -z "$ALLOW_DIRTY" ]; then
  echo "Uncommitted changes: commit first so the image matches a commit (or set ALLOW_DIRTY=1)." >&2
  exit 1
fi

SHA="$(git rev-parse --short HEAD)"
TAGS="latest $SHA"
VERSION="$(git tag --points-at HEAD | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1)"
if [ -n "$VERSION" ]; then
  V="${VERSION#v}"
  TAGS="$TAGS $V ${V%.*}"
fi

ARGS=""
for t in $TAGS; do ARGS="$ARGS -t $REPO:$t"; done

echo "Building $REPO with tags: $TAGS"
# shellcheck disable=SC2086
docker buildx build --platform linux/amd64,linux/arm64 $ARGS --push .
echo "Pushed $REPO: $TAGS"
