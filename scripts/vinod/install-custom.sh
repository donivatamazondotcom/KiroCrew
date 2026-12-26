#!/usr/bin/env bash
# Swap /Applications/KiroCrew.app for a custom build, with a data-home backup.
# Vinod runs this himself in Terminal.app. Agents must not start it: Kiro Crew
# refuses any agent action that stops its gateway, and this script stops it.
#
# Usage:   bash scripts/vinod/install-custom.sh <built KiroCrew.app>
# Dry run: KC_DRYRUN_ROOT=/tmp/kc-dry-<stamp> bash scripts/vinod/install-custom.sh <app>
# Spec: donivatamazondotcom/01-inbox/Custom Kiro Crew build - spec.md (Install, Test 9)
set -uo pipefail

NEW_APP="${1:?usage: install-custom.sh <built KiroCrew.app>}"
NEW_APP="${NEW_APP%/}"
STAMP="$(date +%Y%m%d-%H%M%S)"
PORT=5476
DRY="${KC_DRYRUN_ROOT:-}"

if [ -n "$DRY" ]; then
  case "$DRY" in
    /tmp/*|/private/tmp/*) ;;
    *) echo "KC_DRYRUN_ROOT must be under /tmp or /private/tmp" >&2; exit 1 ;;
  esac
  APPS="$DRY/Applications"
  BK="$DRY/backups"
  DATA="$DRY/crew"
  PENDING="$DRY/updater-pending"
  mkdir -p "$APPS" "$BK" "$DATA" "$PENDING"
  [ -d "$APPS/KiroCrew.app" ] || ditto /Applications/KiroCrew.app "$APPS/KiroCrew.app"
  [ -f "$DATA/config.json" ] || echo '{}' > "$DATA/config.json"
else
  APPS=/Applications
  BK="$HOME/Documents/KiroCrew-backups"
  DATA="$HOME/.kiro/crew"
  PENDING="$HOME/Library/Caches/kirocrew-desktop-updater/pending"
fi
TARGET="$APPS/KiroCrew.app"
mkdir -m 700 -p "$BK"
LOG="$BK/install-$STAMP.log"
log() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }
run_open() { if [ -n "$DRY" ]; then log "dry run: would run: open $1"; else open "$1"; fi; }
die_before_change() { log "ABORT (nothing changed): $*"; exit 1; }

STEP=0
STOCK_MOVED=""     # path of the stock .app once step 5 moved it
SWAPPED=0          # 1 once the second rename succeeded
ZIP_PART=""

on_signal() {
  log "interrupted at step $STEP"
  if [ "$STEP" -lt 2 ]; then log "nothing changed"; exit 130; fi
  if [ "$SWAPPED" = 0 ]; then
    rm -rf "$TARGET.new"
    if [ -n "$STOCK_MOVED" ] && [ ! -e "$TARGET" ] && [ -d "$STOCK_MOVED" ]; then
      mv "$STOCK_MOVED" "$TARGET" && log "stock app put back"
    fi
  else
    if [ -n "$ZIP_PART" ] && [ -f "$ZIP_PART" ]; then
      rm -f "$ZIP_PART"; log "half-written stock zip deleted; stock .app kept at $STOCK_MOVED"
    fi
  fi
  run_open "$TARGET"
  exit 130
}
trap on_signal INT TERM

abort_relaunch() {
  log "ABORT: $*"
  if [ "$SWAPPED" = 0 ]; then
    rm -rf "$TARGET.new"
    if [ -n "$STOCK_MOVED" ] && [ ! -e "$TARGET" ]; then mv "$STOCK_MOVED" "$TARGET"; log "stock app put back"; fi
  fi
  run_open "$TARGET"
  exit 1
}

log "install of $NEW_APP into $TARGET (dry run: ${DRY:-no})"

# --- 0a. Refuse to run inside Crew's own process tree ------------------------
STEP=0
GW_PID="$(lsof -nP -t -iTCP:$PORT -sTCP:LISTEN 2>/dev/null | head -1 || true)"
if [ -n "${KIROCREW_TERMINAL:-}" ]; then
  die_before_change "running in Crew's terminal panel; run this from Terminal.app"
fi
pid=$$
while [ -n "$pid" ] && [ "$pid" -gt 1 ]; do
  cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
  if [ -n "$GW_PID" ] && [ "$pid" = "$GW_PID" ]; then
    die_before_change "the Crew gateway (pid $pid) is an ancestor; run this from Terminal.app"
  fi
  case "$cmd" in
    /Applications/KiroCrew.app/*|"$HOME"/.kiro/crew/*)
      die_before_change "ancestor pid $pid runs from Crew ($cmd); run this from Terminal.app" ;;
  esac
  pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')"
done

# --- 0. Pre-checks -----------------------------------------------------------
FREE_GB="$(df -g "$HOME" | awk 'NR==2 {print $4}')"
[ "${FREE_GB:-0}" -ge 10 ] || die_before_change "only ${FREE_GB} GiB free; need 10"
[ -d "$NEW_APP/Contents" ] || die_before_change "no app at $NEW_APP"
codesign --verify --deep "$NEW_APP" 2>>"$LOG" || die_before_change "built app fails codesign --verify"
NEW_V="$(plutil -extract CFBundleShortVersionString raw "$NEW_APP/Contents/Info.plist")"
CUR_V="$(plutil -extract CFBundleShortVersionString raw "$TARGET/Contents/Info.plist")"
log "installed version $CUR_V, new version $NEW_V"
for z in "$PENDING"/*.zip; do
  [ -f "$z" ] || continue
  ZV="$(unzip -p "$z" 'KiroCrew.app/Contents/Info.plist' 2>/dev/null | plutil -extract CFBundleShortVersionString raw - 2>/dev/null || true)"
  [ -n "$ZV" ] || { log "updater zip $z has no readable version; ignored"; continue; }
  NEWEST="$(printf '%s\n%s\n' "$CUR_V" "$ZV" | sort -V | tail -1)"
  if [ "$ZV" != "$CUR_V" ] && [ "$NEWEST" = "$ZV" ]; then
    die_before_change "stock update $ZV is downloaded (installed $CUR_V); install it from About (or delete $z) and rerun"
  fi
  log "leftover updater zip $ZV ($z); not fatal"
done
log "gateway on $PORT: pid ${GW_PID:-none}, ppid $( [ -n "$GW_PID" ] && ps -o ppid= -p "$GW_PID" | tr -d ' ' || echo -)"

# --- 1. Wait for Vinod's quit ------------------------------------------------
STEP=1
if [ -n "$DRY" ]; then
  log "dry run: skipping the wait for Crew to quit"
else
  if pgrep -x KiroCrew >/dev/null 2>&1 || pgrep -f '^/Applications/KiroCrew\.app/Contents/MacOS/KiroCrew' >/dev/null; then
    log "Quit Kiro Crew now (Cmd-Q). Waiting… (Ctrl-C cancels, nothing changed yet)"
  fi
  while pgrep -f '^/Applications/KiroCrew\.app/Contents/MacOS/KiroCrew' >/dev/null; do sleep 2; done
  log "app has quit"
  if pgrep -x ShipIt >/dev/null 2>&1; then die_before_change "ShipIt (stock updater) is running"; fi
  V2="$(plutil -extract CFBundleShortVersionString raw "$TARGET/Contents/Info.plist")"
  [ "$V2" = "$CUR_V" ] || die_before_change "installed version changed during quit ($CUR_V -> $V2)"
fi

# --- 2. Stop the gateway and wait for the data home to be free --------------
STEP=2
if [ -n "$DRY" ]; then
  log "dry run: skipping the gateway stop and its wait"
else
  CLI="$TARGET/Contents/Resources/backend-dist/kirocrew-backend/bin/kirocrew"
  if "$CLI" stop --port "$PORT" >>"$LOG" 2>&1; then log "gateway stop: ok"; else log "gateway stop: exit $? (not fatal)"; fi
  deadline=$(( $(date +%s) + 120 ))
  while :; do
    p1="$(pgrep -f '^/Applications/KiroCrew\.app/Contents/' || true)"
    p2="$(lsof -nP -t -iTCP:$PORT -sTCP:LISTEN 2>/dev/null || true)"
    p3="$(lsof -t "$DATA/gateway.lock" 2>/dev/null || true)"
    p4="$(lsof -nP +D "$DATA" 2>/dev/null | awk '$5=="REG" {print $2}' | sort -u || true)"
    [ -z "$p1$p2$p3$p4" ] && break
    if [ "$(date +%s)" -ge "$deadline" ]; then
      for x in $p1 $p2 $p3 $p4; do log "still running: $x $(ps -o command= -p "$x" | cut -c1-160)"; done
      abort_relaunch "gateway or data home still busy after 120 s"
    fi
    sleep 2
  done
  lsof -nP +D "$DATA" 2>/dev/null | awk 'NR>1 && $5!="REG" {print "ignored holder: " $1 " pid " $2 " " $5}' | sort -u >> "$LOG" || true
  log "gateway stopped; port $PORT and data home free"
fi

# --- 3. Back up the data home -----------------------------------------------
STEP=3
log "backing up $DATA to $BK/crew-$STAMP"
ditto "$DATA" "$BK/crew-$STAMP" 2>>"$LOG" || abort_relaunch "data home backup failed"

# --- 4. Stage the new app ------------------------------------------------------
STEP=4
rm -rf "$TARGET.new"
ditto "$NEW_APP" "$TARGET.new" 2>>"$LOG" || abort_relaunch "copy of new app failed"
xattr -dr com.apple.quarantine "$TARGET.new" 2>/dev/null || true
codesign --verify --deep "$TARGET.new" 2>>"$LOG" || abort_relaunch "staged app fails codesign --verify"
[ "$(plutil -extract CFBundleShortVersionString raw "$TARGET.new/Contents/Info.plist")" = "$NEW_V" ] || abort_relaunch "staged app version mismatch"

# --- 5. Swap ---------------------------------------------------------------------
STEP=5
STOCK_NAME="KiroCrew-stock-$CUR_V-$STAMP"
mv "$TARGET" "$BK/$STOCK_NAME.app" 2>>"$LOG" || abort_relaunch "could not move stock app"
STOCK_MOVED="$BK/$STOCK_NAME.app"
if ! mv "$TARGET.new" "$TARGET" 2>>"$LOG"; then abort_relaunch "could not move new app into place"; fi
SWAPPED=1
log "swapped: $TARGET is now $NEW_V; stock saved as $STOCK_MOVED"
log "archiving stock"
if [ -n "$DRY" ]; then sleep 10; fi
ZIP_PART="$BK/$STOCK_NAME.zip"
if ditto -c -k --keepParent "$STOCK_MOVED" "$ZIP_PART" 2>>"$LOG"; then
  ZIP_PART=""
  rm -rf "$STOCK_MOVED" && log "stock archived to $BK/$STOCK_NAME.zip"
else
  rm -f "$ZIP_PART"; ZIP_PART=""; log "stock archive failed; stock .app kept at $STOCK_MOVED"
fi

# --- 6. Relaunch ----------------------------------------------------------------
STEP=6
run_open "$TARGET"
log "done. Log: $LOG"
[ -n "$DRY" ] && log "dry run root: $DRY (delete it when done)"
exit 0
