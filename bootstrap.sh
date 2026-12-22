#!/usr/bin/env bash
#
# One-line installer for aw5d-lcd:
#
#   curl -fsSL https://raw.githubusercontent.com/claygorman/aw5d-linux/main/bootstrap.sh | bash
#
# Fetches the repo into ~/.local/share/aw5d-lcd-src and runs install.sh. No root
# for the driver itself (systemd --user + a udev rule installed via sudo); no
# reboot. Works on Bazzite / SteamOS / other atomic distros because $HOME is
# writable and the cooler's hidraw node is user-writable via the udev rule.
#
set -euo pipefail

REPO_URL="https://github.com/claygorman/aw5d-linux"
SRC_DIR="${AW5D_SRC_DIR:-$HOME/.local/share/aw5d-lcd-src}"

# Everything runs from main(), called on the last line, so that a download cut off
# part-way through `curl | bash` runs nothing at all.
main() {
    echo "[aw5d-lcd] installing from ${REPO_URL}"

    if ! command -v git >/dev/null 2>&1; then
        echo "[aw5d-lcd] error: 'git' is required (it ships on Bazzite). Install it, or" >&2
        echo "           clone the repo manually and run ./install.sh" >&2
        exit 1
    fi

    if [ -d "${SRC_DIR}/.git" ]; then
        local changes commits
        changes="$(git -C "${SRC_DIR}" status --porcelain)"
        commits="$(git -C "${SRC_DIR}" rev-list origin/main..HEAD)"
        if [ -n "${changes}${commits}" ]; then
            echo "[aw5d-lcd] error: ${SRC_DIR} has local changes or commits, which updating" >&2
            echo "           would discard. Move them elsewhere first, then retry." >&2
            exit 1
        fi
        echo "[aw5d-lcd] updating existing checkout in ${SRC_DIR}"
        git -C "${SRC_DIR}" fetch --depth 1 -q origin main
        git -C "${SRC_DIR}" reset --hard -q origin/main
    else
        # git itself refuses to clone into a directory that already has content.
        git clone --depth 1 -q "${REPO_URL}" "${SRC_DIR}"
    fi

    exec bash "${SRC_DIR}/install.sh" "$@"
}

main "$@"
