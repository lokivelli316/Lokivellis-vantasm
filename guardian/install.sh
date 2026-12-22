#!/data/data/com.termux/files/usr/bin/bash
# Adds the Vantasm guardian to an existing installation.
#   bash guardian/install.sh              install, repair, connect, supervise
#   bash guardian/install.sh --uninstall  put every replaced file back
# Never touches config.json, credentials, receipts, Surgeon source or any other service.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
H="${FORGE_SURGEON_HOME:-$HOME/.forge-surgeon}"
G="$H/guardian"; P="${PREFIX:-/data/data/com.termux/files/usr}"; BIN="$P/bin"
BOOT="$HOME/.termux/boot/vantasm-guardian"; SVC="$P/var/service/vantasm-guardian"
umask 077

if [ "${1:-}" = "--uninstall" ]; then
  BK="$(cat "$G/install-backup" 2>/dev/null || true)"
  [ -d "$BK" ] || { echo "HOLD: no install backup recorded"; exit 4; }
  [ -d "$SVC" ] && { command -v sv >/dev/null && sv down "$SVC" >/dev/null 2>&1 || true; rm -rf "$SVC"; }
  pkill -f "$G/vantasm-sentinel.sh" 2>/dev/null || true
  pkill -f "$G/vantasm_guardian.py watch" 2>/dev/null || true
  while read -r name dest; do
    if [ -e "$BK/$name" ] || [ -L "$BK/$name" ]; then rm -f "$dest"; cp -a "$BK/$name" "$dest"; else rm -f "$dest"; fi
  done <"$BK/index"
  rm -f "$BOOT"
  echo "PASS: previous Vantasm command files restored. Guardian evidence kept in $G"
  exit 0
fi

[ -f "$H/config.json" ] || [ -d "$H/backups" ] || { echo "HOLD: no Vantasm installation at $H"; exit 4; }
command -v python3 >/dev/null || { echo "HOLD: python is required (pkg install python)"; exit 4; }
python3 - "$SRC/guardian/vantasm_guardian.py" <<'PY'
import ast,sys; ast.parse(open(sys.argv[1],"rb").read())
PY
(cd "$SRC/guardian" && sha256sum -c --quiet SHA256SUMS) || { echo "HOLD: download is damaged; nothing changed"; exit 4; }

mkdir -p "$G/safe"; chmod 700 "$G"
BK="$H/backups/guardian-install-$(date -u +%Y%m%dT%H%M%SZ)"
first=0; [ -f "$G/install-backup" ] || first=1
if [ "$first" = 1 ]; then
  mkdir -p "$BK"; : >"$BK/index"
  keep(){ echo "$1 $2" >>"$BK/index"; if [ -e "$2" ] || [ -L "$2" ]; then cp -a "$2" "$BK/$1"; fi; }
  keep bin-vantasm "$BIN/vantasm"; keep bin-bridge-up "$BIN/vantasm-bridge-up"
  keep vantasm-wrapper "$H/vantasm-wrapper"; keep vantasm-bridge-up "$H/vantasm-bridge-up"; keep vantasm-launch "$H/vantasm-launch"
  # Whatever answered `vantasm` before stays reachable as `vantasm core ...`
  if [ ! -x "$H/vantasm-core" ] && [ -e "$BIN/vantasm" ]; then cp -L "$BIN/vantasm" "$H/vantasm-core"; chmod 700 "$H/vantasm-core"; fi
  echo "$BK" >"$G/install-backup"
fi

put(){ cp "$1" "$2.tmp.$$"; chmod "$3" "$2.tmp.$$"; mv -f "$2.tmp.$$" "$2"; }
put "$SRC/guardian/vantasm_guardian.py" "$G/safe/vantasm_guardian.py" 600
(cd "$G/safe" && sha256sum vantasm_guardian.py >engine.sha256)
put "$SRC/guardian/vantasm_guardian.py" "$G/vantasm_guardian.py" 600
put "$SRC/guardian/vantasm-sentinel.sh" "$G/vantasm-sentinel.sh" 700
put "$SRC/guardian/install.sh" "$G/install.sh" 700

SH="$(command -v bash)"
cat >"$G/core-shim" <<X
#!$SH
exec python3 "$G/vantasm_guardian.py" up --connect-only
X
cat >"$H/vantasm-wrapper.new" <<X
#!$SH
# Vantasm command. Connection, recovery and upgrades go to the guardian; the rest is unchanged.
export FORGE_SURGEON_HOME="\${FORGE_SURGEON_HOME:-$H}"
H="\$FORGE_SURGEON_HOME"; E="\$H/guardian/vantasm_guardian.py"
if ! (cd "\$H/guardian" && sha256sum -c --status safe/engine.sha256) 2>/dev/null; then cp "\$H/guardian/safe/vantasm_guardian.py" "\$E"; fi
case "\${1:-status}" in
  launch|up|status|doctor|health|repair|recover|upgrade|rollback|debug|ensure|mode|down|credential|verify-bridge|version)
    [ "\$#" -gt 0 ] || set -- status
    exec python3 "\$E" "\$@" ;;
  core) shift; exec "\$H/vantasm-core" "\$@" ;;
  files) shift; exec "\$H/vantasm-files" "\$@" ;;
  explorer) shift; exec "\$H/vantasm-files" up "\$@" ;;
  relief) shift; exec "\$H/vantasm-files" inventory "\$@" ;;
  *) exec "\$H/vantasm-core" "\$@" ;;
esac
X
cat >"$H/vantasm-bridge-up.new" <<X
#!$SH
exec python3 "$G/vantasm_guardian.py" bridge-up
X
chmod 700 "$G/core-shim" "$H/vantasm-wrapper.new" "$H/vantasm-bridge-up.new"
mv -f "$H/vantasm-wrapper.new" "$H/vantasm-wrapper"; mv -f "$H/vantasm-bridge-up.new" "$H/vantasm-bridge-up"
ln -sfn "$H/vantasm-wrapper" "$BIN/vantasm"; ln -sfn "$H/vantasm-bridge-up" "$BIN/vantasm-bridge-up"
# Only replace the pack launcher when it is byte-for-byte the released version with the 8765 bug.
if [ -f "$H/vantasm-launch" ] && sha256sum "$H/vantasm-launch" | grep -q '^2fda96a540a9c1e2153302c92796d2488ec1741814a789a767dd7784769e3f56'; then
  put "$SRC/scripts/vantasm-launch.sh" "$H/vantasm-launch" 700
fi

mkdir -p "$HOME/.termux/boot"
printf '#!%s\ncommand -v termux-wake-lock >/dev/null && termux-wake-lock\nexport FORGE_SURGEON_HOME="%s"\nexec bash "%s/vantasm-sentinel.sh" >>"%s/sentinel.log" 2>&1\n' "$SH" "$H" "$G" "$G" >"$BOOT"
chmod 700 "$BOOT"
if command -v sv >/dev/null 2>&1 && [ -d "$P/var/service" ]; then
  mkdir -p "$SVC"
  printf '#!%s\nexport HOME="%s" FORGE_SURGEON_HOME="%s"\nexec bash "%s/vantasm-sentinel.sh" >>"%s/sentinel.log" 2>&1\n' "$SH" "$HOME" "$H" "$G" "$G" >"$SVC/run"
  chmod 700 "$SVC/run"
fi
if command -v termux-job-scheduler >/dev/null 2>&1; then
  printf '#!%s\nexport FORGE_SURGEON_HOME="%s"\nexec python3 "%s/vantasm_guardian.py" ensure\n' "$SH" "$H" "$G" >"$G/job.sh"; chmod 700 "$G/job.sh"
  timeout 15 termux-job-scheduler --script "$G/job.sh" --period-ms 900000 --persisted true --job-id 8773 >/dev/null 2>&1 || true
fi
echo "PASS: guardian installed. Previous command files saved in $(cat "$G/install-backup")"
# If an older guardian is running, let the supervisor restart it on the new code.
pkill -f "$G/vantasm_guardian.py watch" 2>/dev/null || true
[ "${VANTASM_INSTALL_ONLY:-}" = 1 ] || exec "$H/vantasm-wrapper" launch --connect-only
