#!/usr/bin/env bash
# =============================================================================
#  MontaggioVacanze & Manifest Studio - setup_venv.sh
#  Crea o aggiorna l'ambiente virtuale .venv accanto a questo script e verifica
#  tutte le dipendenze (import reali + ffmpeg incorporato + versione OpenCV).
#  Funziona su Linux, macOS e Windows (Git Bash / MSYS2 / WSL).
#
#  Uso:  ./setup_venv.sh [--upgrade] [--python /percorso/python3] [--with-tests]
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${VENV_DIR:-$SCRIPT_DIR/.venv}"
UPGRADE=0
WITH_TESTS=1
PYTHON_BIN="${PYTHON:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --upgrade) UPGRADE=1; shift ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    --with-tests) WITH_TESTS=1; shift ;;
    --no-tests) WITH_TESTS=0; shift ;;
    -h|--help)
      sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Opzione sconosciuta: $1" >&2; exit 2 ;;
  esac
done

info()  { printf '\033[1;36m[setup]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[ ok  ]\033[0m %s\n' "$*"; }
fail()  { printf '\033[1;31m[errore]\033[0m %s\n' "$*" >&2; exit 1; }

# ---- 1. Trova un interprete Python >= 3.10 ----------------------------------
find_python() {
  local c
  for c in "$PYTHON_BIN" python3.13 python3.12 python3.11 python3.10 python3 python py; do
    [[ -z "$c" ]] && continue
    if command -v "$c" >/dev/null 2>&1; then
      if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        echo "$c"; return 0
      fi
    fi
  done
  return 1
}
PY="$(find_python)" || fail "Serve Python 3.10 o superiore (installalo da https://www.python.org)."
ok "Interprete: $("$PY" -c 'import sys; print(sys.executable, sys.version.split()[0])')"

# ---- 2. Crea il venv (se manca) ---------------------------------------------
if [[ ! -d "$VENV_DIR" ]]; then
  info "Creo l'ambiente virtuale in $VENV_DIR"
  "$PY" -m venv "$VENV_DIR" || fail "Impossibile creare il venv (su Debian/Ubuntu: sudo apt install python3-venv)."
else
  info "Ambiente virtuale esistente: $VENV_DIR (aggiornamento)"
fi

if [[ -x "$VENV_DIR/bin/python" ]]; then
  VPY="$VENV_DIR/bin/python"
elif [[ -x "$VENV_DIR/Scripts/python.exe" ]]; then
  VPY="$VENV_DIR/Scripts/python.exe"
else
  fail "Python del venv non trovato in $VENV_DIR"
fi

# ---- 3. Installa / aggiorna le dipendenze -----------------------------------
PKGS=(
  "moviepy>=2.0.0"
  "opencv-python-headless"
  "pillow"
  "pillow-heif"
  "numpy"
  "scipy"
  "timezonefinder"
  "babel"
  "imageio"
  "imageio-ffmpeg"
)
[[ "$WITH_TESTS" == "1" ]] && PKGS+=("pytest")

info "Aggiorno pip/setuptools/wheel"
"$VPY" -m pip install --disable-pip-version-check -q --upgrade pip setuptools wheel

PIP_FLAGS=(--disable-pip-version-check -q)
[[ "$UPGRADE" == "1" ]] && PIP_FLAGS+=(--upgrade)
info "Installo le dipendenze: ${PKGS[*]}"
"$VPY" -m pip install "${PIP_FLAGS[@]}" "${PKGS[@]}"
# Foto RAW (CR2, NEF, ARW, DNG...): opzionali, l'app funziona anche senza
info "Installo il supporto alle foto RAW (rawpy, exifread)"
"$VPY" -m pip install "${PIP_FLAGS[@]}" rawpy exifread \
  || echo "   ! rawpy/exifread non installati: le foto RAW verranno ignorate"

# ---- 4. Verifica reale degli import ------------------------------------------
info "Verifico gli import e ffmpeg"
"$VPY" - <<'PYEOF'
import os, sys, subprocess
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
mods = ["moviepy", "cv2", "PIL", "pillow_heif", "numpy", "scipy", "scipy.spatial",
        "timezonefinder", "babel", "imageio_ffmpeg"]
bad = []
for m in mods:
    try:
        mod = __import__(m)
        ver = getattr(mod, "__version__", "")
        print(f"   - {m:<16} {ver}")
    except Exception as e:  # pragma: no cover
        bad.append((m, e))
if bad:
    for m, e in bad:
        print(f"   ! import fallito: {m}: {e}")
    sys.exit(1)
import cv2, imageio_ffmpeg
exe = imageio_ffmpeg.get_ffmpeg_exe()
out = subprocess.run([exe, "-hide_banner", "-version"], capture_output=True, text=True)
print("   - ffmpeg         ", out.stdout.splitlines()[0] if out.stdout else exe)
major = int(cv2.__version__.split(".")[0])
print(f"   - OpenCV major    {major}  FaceDetectorYN={hasattr(cv2, 'FaceDetectorYN')}  "
      f"CascadeClassifier={hasattr(cv2, 'CascadeClassifier')}")
from moviepy import VideoClip, AudioArrayClip, CompositeAudioClip  # noqa: F401  (MoviePy 2.x API)
print("   - MoviePy 2.x API OK")
PYEOF
ok "Dipendenze verificate."

for f in montaggio_vacanze.py manifest_editor_web.py install_systemd_service.sh setup_venv.sh; do
  [[ -f "$SCRIPT_DIR/$f" ]] && chmod +x "$SCRIPT_DIR/$f" 2>/dev/null || true
done

cat <<MSG

Ambiente pronto. Comandi rapidi:
  source "$VENV_DIR/bin/activate"
  python montaggio_vacanze.py --media-dir ~/Foto/Viaggio --music-dir ~/Musica/Viaggio -o viaggio.mp4 --title "Estate 2026"
  python manifest_editor_web.py          # web app su http://127.0.0.1:8090
  python -m pytest -q tests/             # test di verifica
MSG
