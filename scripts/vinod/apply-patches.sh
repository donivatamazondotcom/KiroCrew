#!/usr/bin/env bash
# Rebuild vinod/custom from an upstream stable tag plus scripts/vinod/patches.txt.
# Usage: bash scripts/vinod/apply-patches.sh vX.Y.Z
# Run from a clean clone. Stops on any git am conflict.
set -euo pipefail
TAG="${1:?usage: apply-patches.sh vX.Y.Z}"
[[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "not a bare stable tag: $TAG" >&2; exit 1; }
cd "$(git rev-parse --show-toplevel)"
[ -z "$(git status --porcelain)" ] || { echo "tree is dirty; commit or clean first" >&2; exit 1; }

# Keep this branch's own scripts across the reset.
KEEP="$(mktemp -d)"
cp -R scripts/vinod "$KEEP/"

git fetch --depth 1 https://github.com/kirodotdev/KiroCrew.git "refs/tags/$TAG:refs/tags/$TAG"
git switch -C vinod/custom "$TAG"

while read -r name url branch base; do
  case "$name" in ''|'#'*) continue ;; esac
  echo "== patch $name ($branch from $base)"
  git fetch --depth 30 "$url" "refs/heads/$branch:refs/remotes/patch/$name"
  git format-patch -q --stdout "$base..patch/$name" > "$KEEP/$name.patch"
  # Spec docs are left out: they drift between main and release branches.
  git am --exclude='docs/system-specs/*' "$KEEP/$name.patch"
done < "$KEEP/vinod/patches.txt"

mkdir -p scripts/vinod
cp -R "$KEEP/vinod/." scripts/vinod/
git add scripts/vinod
git commit -q -m "chore(vinod): custom build scripts" || true
rm -rf "$KEEP"
git log --oneline "$TAG..HEAD"
