#!/bin/sh
# Build the image for Intel (NAS) and ARM, and push it to Docker Hub.
# Run from a normal Terminal window (Docker needs the macOS keychain for your login).
set -e
cd "$(dirname "$0")/.."
REPO="${REPO:-marcoslealdev/emporia-energy}"
TAG="$(git rev-parse --short HEAD)"
docker buildx build --platform linux/amd64,linux/arm64 \
  -t "$REPO:latest" -t "$REPO:$TAG" --push .
echo "Pushed $REPO:latest and $REPO:$TAG"
