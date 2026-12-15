#!/usr/bin/env bash
# =============================================================================
#  MontaggioVacanze & Manifest Studio - install_systemd_service.sh
#  Installa manifest_editor_web.py come servizio systemd sempre attivo, usando
#  il percorso di questo script e l'utente corrente.
#
#  Uso:
#    ./install_systemd_service.sh [--user|--system] [--host 127.0.0.1] [--port 8090]
#                                 [--workdir DIR] [--name manifest-studio]
#  --workdir: cartella dei progetti (default ~/MontaggioVacanze-dati/progetti, mai la cartella del codice)
#    ./install_systemd_service.sh --uninstall [--user|--system]
#    ./install_systemd_service.sh --print        # mostra solo il file .service
#
#  --user   (default) servizio utente (~/.config/systemd/user), nessun sudo;
#           abilita il "linger" per avviarlo anche senza login grafico.
#  --system servizio di sistema (/etc/systemd/system) che gira come utente corrente (sudo).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="user"
HOST="127.0.0.1"
PORT="8090"
WORKDIR="${MONTAGGIO_DATA_DIR:-$HOME/MontaggioVacanze-dati}/progetti"   # cartella dati, fuori dal codice
NAME="manifest-studio"
ACTION="install"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) MODE="user"; shift ;;
    --system) MODE="system"; shift ;;
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --workdir) mkdir -p "$2"; WORKDIR="$(cd "$2" && pwd)"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --print) ACTION="print"; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Opzione sconosciuta: $1" >&2; exit 2 ;;
  esac
done

info() { printf '\033[1;36m[systemd]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[errore]\033[0m %s\n' "$*" >&2; exit 1; }

RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"
VPY="$SCRIPT_DIR/.venv/bin/python"
APP="$SCRIPT_DIR/manifest_editor_web.py"
UNIT="$NAME.service"

if [[ "$MODE" == "user" ]]; then
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  SCTL=(systemctl --user)
  WANTED="default.target"
  USER_LINES=""
  SUDO=()
else
  UNIT_DIR="/etc/systemd/system"
  SCTL=(sudo systemctl)
  WANTED="multi-user.target"
  USER_LINES="User=$RUN_USER
Group=$RUN_GROUP"
  SUDO=(sudo)
fi

unit_content() {
  cat <<UNITEOF
[Unit]
Description=MontaggioVacanze & Manifest Studio (web app locale su $HOST:$PORT)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
$USER_LINES
WorkingDirectory=$WORKDIR
Environment=PYTHONUNBUFFERED=1
Environment=OPENCV_LOG_LEVEL=ERROR
Environment=HOME=$HOME
ExecStart="$VPY" "$APP" --host $HOST --port $PORT --workdir "$WORKDIR" --no-browser
Restart=always
RestartSec=3
KillMode=mixed
TimeoutStopSec=15
Nice=5

[Install]
WantedBy=$WANTED
UNITEOF
}

if [[ "$ACTION" == "print" ]]; then
  unit_content
  exit 0
fi

command -v systemctl >/dev/null 2>&1 || fail "systemctl non trovato: questo sistema non usa systemd."

if [[ "$ACTION" == "uninstall" ]]; then
  info "Disinstallo $UNIT ($MODE)"
  "${SCTL[@]}" disable --now "$UNIT" 2>/dev/null || true
  "${SUDO[@]}" rm -f "$UNIT_DIR/$UNIT"
  "${SCTL[@]}" daemon-reload
  info "Fatto."
  exit 0
fi

[[ -x "$VPY" ]] || fail "Ambiente .venv non trovato: esegui prima ./setup_venv.sh"
[[ -f "$APP" ]] || fail "manifest_editor_web.py non trovato in $SCRIPT_DIR"
"$VPY" -c "import montaggio_vacanze" 2>/dev/null || (cd "$SCRIPT_DIR" && "$VPY" -c "import montaggio_vacanze") || fail "Import fallito: verifica le dipendenze (./setup_venv.sh)"

case "$WORKDIR/" in "$SCRIPT_DIR"/*) fail "La cartella progetti ($WORKDIR) e' dentro la cartella del codice: scegline una separata con --workdir" ;; esac
mkdir -p "$WORKDIR"
info "Installo $UNIT in $UNIT_DIR (utente: $RUN_USER, cartella progetti: $WORKDIR)"
"${SUDO[@]}" mkdir -p "$UNIT_DIR"
unit_content | "${SUDO[@]}" tee "$UNIT_DIR/$UNIT" >/dev/null
"${SCTL[@]}" daemon-reload
"${SCTL[@]}" enable --now "$UNIT"

if [[ "$MODE" == "user" ]] && command -v loginctl >/dev/null 2>&1; then
  if loginctl enable-linger "$RUN_USER" 2>/dev/null; then
    info "Linger abilitato: il servizio parte anche senza login."
  else
    info "Per avviarlo anche senza login: sudo loginctl enable-linger $RUN_USER"
  fi
fi

sleep 1
"${SCTL[@]}" --no-pager --lines=5 status "$UNIT" || true
SHOW_HOST="$HOST"; [[ "$HOST" == "0.0.0.0" ]] && SHOW_HOST="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<MSG

Servizio attivo: http://${SHOW_HOST:-127.0.0.1}:$PORT/
  stato:     ${SCTL[*]} status $UNIT
  log:       journalctl $( [[ "$MODE" == "user" ]] && echo "--user" ) -u $UNIT -f
  riavvio:   ${SCTL[*]} restart $UNIT
  rimozione: $0 --uninstall --$MODE --name $NAME
MSG
