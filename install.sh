#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# AI Operating Assistant — one-line installer for Linux & macOS
#
#   curl -fsSL https://raw.githubusercontent.com/Shanu-Git2002/Ai-operating-assistant/main/install.sh | bash
#
# What it does:
#   1. Finds a suitable Python (3.11–3.13), tells you how to get one if missing
#   2. Installs the system audio library the microphone needs (Linux: PortAudio)
#   3. Clones the repository into ~/Ai-operating-assistant (or updates it)
#   4. Creates an isolated .venv and runs the project's own setup.py inside it
#   5. Adds an `assistant` command and a desktop launcher, so starting it is
#      one word — no cd, no activate
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail

REPO_URL="https://github.com/Shanu-Git2002/Ai-operating-assistant.git"
INSTALL_DIR="${ASSISTANT_HOME:-$HOME/Ai-operating-assistant}"
CMD_NAME="assistant"

say()  { printf '\n\033[1;36m▶ %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m✔ %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31m✘ %s\033[0m\n' "$*" >&2; exit 1; }

OS="$(uname -s)"   # Linux | Darwin

# ── 1. Python 3.11–3.13 ───────────────────────────────────────────────────────
find_python() {
    for p in python3.13 python3.12 python3.11 python3 python; do
        if command -v "$p" >/dev/null 2>&1; then
            if "$p" -c 'import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] else 1)' 2>/dev/null; then
                echo "$p"; return 0
            fi
        fi
    done
    return 1
}

say "Checking Python…"
if ! PY="$(find_python)"; then
    if [ "$OS" = "Darwin" ]; then
        die "Python 3.11+ not found. Install it with:  brew install python@3.12  — then re-run this installer."
    else
        die "Python 3.11+ not found. Install it with:  sudo apt install python3.12 python3.12-venv  (or your distro's equivalent) — then re-run this installer."
    fi
fi
ok "Using $("$PY" --version 2>&1) ($PY)"

# ── 2. System dependencies ────────────────────────────────────────────────────
if [ "$OS" = "Linux" ]; then
    say "Checking system libraries (microphone & venv support)…"
    MISSING=()
    ldconfig -p 2>/dev/null | grep -q libportaudio || MISSING+=(libportaudio2)
    "$PY" -m venv --help >/dev/null 2>&1 || MISSING+=("python3-venv")
    command -v git >/dev/null 2>&1 || MISSING+=(git)
    if [ "${#MISSING[@]}" -gt 0 ]; then
        if command -v apt-get >/dev/null 2>&1; then
            echo "Installing: ${MISSING[*]} (needs sudo)"
            sudo apt-get update -qq && sudo apt-get install -y "${MISSING[@]}" \
                || die "Could not install ${MISSING[*]}. Install them manually and re-run."
        else
            die "Please install these with your package manager, then re-run: ${MISSING[*]}"
        fi
    fi
    ok "System libraries OK"
else
    command -v git >/dev/null 2>&1 || die "git not found. Install the Xcode command line tools first:  xcode-select --install"
fi

# ── 3. Get the code ───────────────────────────────────────────────────────────
if [ -d "$INSTALL_DIR/.git" ]; then
    say "Existing install found — updating $INSTALL_DIR…"
    git -C "$INSTALL_DIR" pull --ff-only || echo "⚠ Could not fast-forward (local changes?). Continuing with the current copy."
else
    say "Cloning into $INSTALL_DIR…"
    git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# ── 4. Virtual environment + project setup ────────────────────────────────────
if [ ! -f .venv/bin/python ]; then
    say "Creating virtual environment…"
    "$PY" -m venv .venv
fi
say "Installing dependencies (this is the long part — a few minutes)…"
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python setup.py

# ── 5. Launcher command + desktop entry ───────────────────────────────────────
say "Creating the '$CMD_NAME' command…"
BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/$CMD_NAME" <<EOF
#!/usr/bin/env bash
cd "$INSTALL_DIR"
exec "$INSTALL_DIR/.venv/bin/python" main.py "\$@"
EOF
chmod +x "$BIN_DIR/$CMD_NAME"

if [ "$OS" = "Linux" ] && [ -d "$HOME/.local/share" ]; then
    mkdir -p "$HOME/.local/share/applications"
    cat > "$HOME/.local/share/applications/ai-operating-assistant.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=AI Operating Assistant
Comment=Voice-first AI that runs your computer
Exec=$BIN_DIR/$CMD_NAME
Path=$INSTALL_DIR
Terminal=false
Categories=Utility;
EOF
fi

case ":$PATH:" in
    *":$BIN_DIR:"*) PATH_HINT="" ;;
    *) PATH_HINT="  (new terminal may be needed, or run:  export PATH=\"\$HOME/.local/bin:\$PATH\")" ;;
esac

printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n'
ok "Installed! Start the assistant any time with:"
printf '\n      \033[1m%s\033[0m%s\n\n' "$CMD_NAME" "$PATH_HINT"
echo "First launch asks for your free Gemini API key (aistudio.google.com)."
echo "Install folder: $INSTALL_DIR"
