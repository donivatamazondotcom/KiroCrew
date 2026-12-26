#!/usr/bin/env bash
# Build Vinod's custom Kiro Crew desktop app (macOS, host arch, ad-hoc signed).
# Usage: bash scripts/vinod/build-custom.sh <build number N, default 1>
# Spec: donivatamazondotcom/01-inbox/Custom Kiro Crew build - spec.md
set -euo pipefail
N="${1:-1}"
[[ "$N" =~ ^[0-9]+$ ]] || { echo "build number must be a number" >&2; exit 1; }
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
[ -z "$(git status --porcelain)" ] || { echo "tree is dirty; commit or clean first" >&2; exit 1; }

TAG="$(git describe --tags --abbrev=0 2>/dev/null || true)"
BASE="$(sed -nE 's/^__version__ = "([0-9.]+)"$/\1/p' src/kiro_crew/__init__.py | head -1)"
[ -n "$BASE" ] || { echo "could not read __version__" >&2; exit 1; }
echo "tag: ${TAG:-?}  base version: $BASE  build: $N"
echo "patches:"; grep -v '^#' scripts/vinod/patches.txt | sed 's/^/  /'

PKG=website/electron/package.json
restore() {
  git checkout -q -- "$PKG" 2>/dev/null || true
  rm -f src/kiro_crew/BUILD_VERSION /tmp/kc-custom-marker.json
}
trap restore EXIT

# Version stamps: shell <base>-N, backend <base>.N (spec: Build script step 2).
python3 - "$PKG" "$BASE-$N" <<'PY'
import json, sys
p, v = sys.argv[1], sys.argv[2]
d = json.load(open(p))
d["version"] = v
open(p, "w").write(json.dumps(d, indent=2) + "\n")
PY
printf '%s\n' "$BASE.$N" > src/kiro_crew/BUILD_VERSION

cat > /tmp/kc-custom-marker.json <<'JSON'
{"managedBy": "Vinod's custom build (vinod/custom)", "checkCommand": "/usr/bin/false", "updateCommand": "/usr/bin/false"}
JSON

UNIVERSAL=0 KIROCREW_MANAGED_INSTALL_MARKER=/tmp/kc-custom-marker.json make desktop

APP="$ROOT/website/electron/dist/mac-arm64/KiroCrew.app"
[ -d "$APP" ] || { echo "no app at $APP" >&2; exit 1; }

# Without Developer ID credentials electron-builder leaves the bundle only
# linker-signed (Identifier=Electron, no sealed resources), which fails
# codesign --verify. Seal it ad hoc under the app's own bundle id.
codesign --force --deep --sign - --identifier com.amazon.kiro.crew "$APP"
codesign --verify --deep --strict "$APP" || { echo "FAIL: codesign --verify" >&2; exit 1; }

# Tests 2 (spec): signature, marker entry, versions.
SIG="$(codesign -dv "$APP" 2>&1 || true)"
case "$SIG" in *Signature=adhoc*) ;; *) echo "FAIL: not ad-hoc signed" >&2; exit 1 ;; esac
case "$SIG" in *Identifier=com.amazon.kiro.crew*) ;; *) echo "FAIL: identifier" >&2; exit 1 ;; esac
TMPX="$(mktemp -d)"
( cd "$TMPX" && npx --yes @electron/asar extract-file "$APP/Contents/Resources/app.asar" EXTERNALLY-MANAGED )
cmp -s "$TMPX/EXTERNALLY-MANAGED" /tmp/kc-custom-marker.json || { echo "FAIL: baked marker differs" >&2; exit 1; }
rm -rf "$TMPX"
SV="$(plutil -extract CFBundleShortVersionString raw "$APP/Contents/Info.plist")"
[ "$SV" = "$BASE-$N" ] || { echo "FAIL: shell version $SV, want $BASE-$N" >&2; exit 1; }
BV="$(cat "$APP"/Contents/Resources/backend-dist/kirocrew-backend/lib/python3*/site-packages/kiro_crew/BUILD_VERSION)"
[ "$BV" = "$BASE.$N" ] || { echo "FAIL: backend BUILD_VERSION $BV, want $BASE.$N" >&2; exit 1; }

echo "OK: $APP"
echo "version $SV / $BV"
echo "(the DMG and zip in dist/ hold the unsealed copy; install from $APP)"
