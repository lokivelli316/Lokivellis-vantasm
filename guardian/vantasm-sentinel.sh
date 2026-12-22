#!/data/data/com.termux/files/usr/bin/bash
# Keeps the Vantasm guardian itself alive. Needs only bash, coreutils and python.
# If the guardian file is damaged it is restored from a hash-checked second copy.
set -u
H="${FORGE_SURGEON_HOME:-$HOME/.forge-surgeon}"
G="$H/guardian"; ENGINE="$G/vantasm_guardian.py"; SAFE="$G/safe"
export FORGE_SURGEON_HOME="$H"
umask 077
wait_s=2
good(){ [ -s "$1/vantasm_guardian.py" ] && (cd "$1" && sha256sum -c --status "$SAFE/engine.sha256") 2>/dev/null; }
while :; do
  if ! good "$G"; then
    if good "$SAFE"; then
      [ -e "$ENGINE" ] && cp -p "$ENGINE" "$G/vantasm_guardian.py.damaged"
      cp -p "$SAFE/vantasm_guardian.py" "$ENGINE.tmp" && mv -f "$ENGINE.tmp" "$ENGINE"
      echo "$(date -u +%FT%TZ) sentinel restored a damaged guardian"
    else
      echo "$(date -u +%FT%TZ) HOLD: both guardian copies fail their hash; rerun the installer"
      sleep 300; continue
    fi
  fi
  began=$(date +%s)
  python3 "$ENGINE" watch & child=$!
  trap 'kill "$child" 2>/dev/null; exit 0' TERM INT
  wait "$child"; rc=$?
  ran=$(( $(date +%s) - began ))
  echo "$(date -u +%FT%TZ) guardian exited rc=$rc after ${ran}s"
  if [ "$ran" -gt 120 ]; then wait_s=2; else wait_s=$(( wait_s * 2 )); [ "$wait_s" -gt 120 ] && wait_s=120; fi
  sleep "$wait_s"
done
