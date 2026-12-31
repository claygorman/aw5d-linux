#!/usr/bin/env bash
#
# Installer for aw5d-lcd — drives the iBUYPOWER AW5D cooler LCD on Linux.
#
# Installs:
#   * the driver           -> ~/.local/share/aw5d-lcd/aw5d_lcd.py
#   * an `aw5d-lcd` command -> ~/.local/bin/aw5d-lcd  (small launcher script; no sudo)
#   * a udev rule          -> /etc/udev/rules.d/99-aw5d-lcd.rules   (needs sudo)
#   * a systemd user unit  -> ~/.config/systemd/user/aw5d-lcd.service
# then enables + starts the service and turns on lingering so the screen keeps
# updating even with no active login session (or after a crash to the desktop).
# Re-running it updates an existing install and restarts the service.
#
# Without systemd (OpenRC, runit, ...) everything but the service is installed, and
# you start `aw5d-lcd` yourself. Root steps use sudo, or doas if sudo is missing.
#
# Usage:  ./install.sh          (install + start)
#         ./install.sh --uninstall
#
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHARE_DIR="$HOME/.local/share/aw5d-lcd"
UNIT_DIR="$HOME/.config/systemd/user"
UDEV_RULE="/etc/udev/rules.d/99-aw5d-lcd.rules"
SERVICE="aw5d-lcd.service"
# Where the `aw5d-lcd` command goes. Override with AW5D_BIN_DIR, e.g.
#   AW5D_BIN_DIR=/usr/local/bin ./install.sh   (system-wide; may prompt for sudo on write)
BIN_DIR="${AW5D_BIN_DIR:-$HOME/.local/bin}"
LAUNCHER="$BIN_DIR/aw5d-lcd"

# `systemctl --user` needs this; it is often unset over SSH, su or cron.
if [[ -z "${XDG_RUNTIME_DIR:-}" && -d "/run/user/$(id -u)" ]]; then
    XDG_RUNTIME_DIR="/run/user/$(id -u)"
    export XDG_RUNTIME_DIR
fi

log() { printf '\033[1;36m[aw5d-lcd]\033[0m %s\n' "$*"; }
die() {  # die MESSAGE [DETAIL...]
    printf '[aw5d-lcd] error: %s\n' "$1" >&2; shift
    [[ $# -eq 0 ]] || printf '[aw5d-lcd]        %s\n' "$@" >&2
    exit 1
}

# Run a command as root, using whatever this machine has.
as_root() {
    if [[ "$(id -u)" -eq 0 ]]; then "$@"
    elif command -v sudo >/dev/null 2>&1; then sudo "$@"
    elif command -v doas >/dev/null 2>&1; then doas "$@"
    else echo "[aw5d-lcd] need root (no sudo or doas found) to run: $*" >&2; return 1
    fi
}

# Find a Python 3.8+ interpreter. 3.8 is the floor because the driver uses bytes.hex(sep=…).
# The system Python comes first, and virtualenvs are skipped, because the service keeps
# using this path long after an activated venv/pyenv version has been deleted.
PYTHON=""
detect_python() {
    local name path
    for name in /usr/bin/python3 python3 python; do
        path="$(command -v "$name" 2>/dev/null)" || continue
        if "$path" -c 'import sys; raise SystemExit(sys.version_info < (3, 8) or sys.prefix != sys.base_prefix)' 2>/dev/null; then
            PYTHON="$path"
            return 0
        fi
    done
    return 1
}

# Apply rule changes to a cooler that is already plugged in.
reload_udev() {
    if ! command -v udevadm >/dev/null 2>&1 || ! as_root udevadm control --reload-rules; then
        log "could not reload udev rules; replug the cooler or reboot to apply them"
        return 0
    fi
    as_root udevadm trigger --subsystem-match=hidraw 2>/dev/null || true
    udevadm settle --timeout=5 2>/dev/null || true
}

uninstall() {
    log "stopping + disabling service"
    systemctl --user disable --now "$SERVICE" 2>/dev/null || true
    rm -f "$UNIT_DIR/$SERVICE"
    systemctl --user daemon-reload 2>/dev/null || true
    rm -rf "$SHARE_DIR" "$HOME/.local/share/aw5d-lcd-src"
    rm -f "$HOME/.config/aw5d-lcd.env"
    rm -f "$LAUNCHER" 2>/dev/null || as_root rm -f "$LAUNCHER"
    if [[ -f "$UDEV_RULE" ]]; then
        log "removing udev rule (needs root)"
        as_root rm -f "$UDEV_RULE"
        reload_udev
    fi
    log "uninstalled. (linger left enabled; disable with: loginctl disable-linger $(id -un))"
}

# NOTE: do NOT name this function `install` — it would shadow the coreutils
# `install` command used below and recurse infinitely.
do_install() {
    if [[ "$(id -u)" -eq 0 && -n "${SUDO_USER:-}" ]]; then
        die "run this as your normal user, not with sudo (it asks for root only where needed)."
    fi
    if ! detect_python; then
        die "Python 3.8+ is required (tried 'python3' and 'python', ignoring virtualenvs)." \
            "install Python 3 and retry (Bazzite/Fedora ship it as 'python3')."
    fi
    log "preflight: python $("$PYTHON" -c 'import sys;print(".".join(map(str,sys.version_info[:3])))') at $PYTHON"

    # This is a systemd --user service, so a user session bus is required. Check it up front
    # and fail with a clear message instead of aborting mid-install under `set -e` later
    # (e.g. `curl | bash` over a bare SSH session with no XDG_RUNTIME_DIR).
    local have_systemd=1
    if ! command -v systemctl >/dev/null 2>&1; then
        have_systemd=0
    elif ! systemctl --user show-environment >/dev/null 2>&1; then
        die "no systemd --user session (systemctl --user can't connect)." \
            "run from a desktop login, or set XDG_RUNTIME_DIR first:" \
            "  export XDG_RUNTIME_DIR=/run/user/\$(id -u)"
    fi

    # The only step that always needs root goes first, so that declining it leaves nothing
    # half-installed. An unchanged rule is skipped, so updates don't ask for a password.
    if ! cmp -s "$REPO_DIR/udev/99-aw5d-lcd.rules" "$UDEV_RULE"; then
        log "installing udev rule -> $UDEV_RULE (needs root)"
        if ! { as_root mkdir -p "${UDEV_RULE%/*}" &&
               as_root install -m 0644 "$REPO_DIR/udev/99-aw5d-lcd.rules" "$UDEV_RULE"; }; then
            die "could not install the udev rule, so the driver couldn't open the LCD." \
                "Nothing was installed."
        fi
        reload_udev
    fi

    log "installing driver -> $SHARE_DIR"
    mkdir -p "$SHARE_DIR"
    install -m 0755 "$REPO_DIR/aw5d_lcd.py" "$SHARE_DIR/aw5d_lcd.py"

    # A convenient `aw5d-lcd` command on PATH. ~/.local/bin (the default) needs no sudo; a
    # system dir via AW5D_BIN_DIR (e.g. /usr/local/bin) does — write with sudo if not writable.
    local launcher_body
    printf -v launcher_body '#!/usr/bin/env bash
# aw5d-lcd launcher (generated by install.sh) — runs the driver with the detected Python.
exec %q -I %q "$@"' "$PYTHON" "$SHARE_DIR/aw5d_lcd.py"
    mkdir -p "$BIN_DIR" 2>/dev/null || as_root mkdir -p "$BIN_DIR"
    if [[ -w "$BIN_DIR" ]]; then
        printf '%s\n' "$launcher_body" > "$LAUNCHER"; chmod 0755 "$LAUNCHER"
    else
        log "launcher dir $BIN_DIR needs root"
        printf '%s\n' "$launcher_body" | as_root tee "$LAUNCHER" >/dev/null; as_root chmod 0755 "$LAUNCHER"
    fi
    log "installing launcher -> $LAUNCHER"
    case ":$PATH:" in
        *":$BIN_DIR:"*) : ;;
        *) log "note: $BIN_DIR isn't on your PATH — add:  export PATH=\"$BIN_DIR:\$PATH\"" ;;
    esac

    # Default config (update interval etc.) — never clobber an existing one.
    mkdir -p "$HOME/.config"
    if [[ ! -f "$HOME/.config/aw5d-lcd.env" ]]; then
        install -m 0644 "$REPO_DIR/aw5d-lcd.env.example" "$HOME/.config/aw5d-lcd.env"
        log "wrote default config -> ~/.config/aw5d-lcd.env (set AW5D_INTERVAL to change update rate)"
    fi

    if [[ "$have_systemd" -eq 0 ]]; then
        log "installed, but NOT set to start by itself: this machine has no systemd."
        log "have your init system or desktop autostart run:  $LAUNCHER"
        log "check the setup now with:  $LAUNCHER doctor"
        return 0
    fi

    mkdir -p "$UNIT_DIR"
    log "installing systemd user unit -> $UNIT_DIR/$SERVICE"
    # Render the unit with the detected interpreter (robust to non-standard python paths).
    # Escape sed-special chars (& \ |) in the path so an unusual prefix can't corrupt the unit.
    local py_esc
    py_esc=$(printf '%s' "$PYTHON" | sed -e 's/[\\&|]/\\&/g')
    sed "s|/usr/bin/python3|$py_esc|" "$REPO_DIR/systemd/$SERVICE" > "$UNIT_DIR/$SERVICE"
    chmod 0644 "$UNIT_DIR/$SERVICE"
    systemctl --user daemon-reload
    systemctl --user enable "$SERVICE"
    # restart, not `enable --now`: that leaves an already-running service on the old code.
    systemctl --user restart "$SERVICE"

    log "enabling linger (service runs without an active login)"
    loginctl enable-linger "$(id -un)" || log "could not enable linger (non-fatal)"

    sleep 1
    if systemctl --user is-active --quiet "$SERVICE"; then
        log "running. the cooler LCD should now show live CPU stats."
        log "commands:  aw5d-lcd doctor  |  aw5d-lcd list  |  aw5d-lcd --help"
        log "no auto-update: re-run the installer (or 'just update') whenever you want the latest."
    else
        log "service is not active — check: journalctl --user -u $SERVICE -n 30"
        exit 1
    fi
}

case "${1:-}" in
    --uninstall|-u) uninstall ;;
    "" ) do_install ;;
    * ) echo "usage: $0 [--uninstall]" >&2; exit 2 ;;
esac
