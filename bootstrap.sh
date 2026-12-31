#!/usr/bin/env bash
#
# One-line installer for aw5d-lcd:
#
#   curl -fsSL https://raw.githubusercontent.com/claygorman/aw5d-linux/main/bootstrap.sh | bash
#
# Installs the latest release. For unreleased development code from main instead:
#
#   curl -fsSL https://raw.githubusercontent.com/claygorman/aw5d-linux/main/bootstrap.sh | AW5D_CHANNEL=main bash
#
# Fetches the repo into ~/.local/share/aw5d-lcd-src and runs install.sh. No root
# for the driver itself (systemd --user + a udev rule installed via sudo); no
# reboot. Works on Bazzite / SteamOS / other atomic distros because $HOME is
# writable and the cooler's hidraw node is user-writable via the udev rule.
#
set -euo pipefail

REPO_URL="https://github.com/claygorman/aw5d-linux"
SRC_DIR="${AW5D_SRC_DIR:-$HOME/.local/share/aw5d-lcd-src}"
CHANNEL="${AW5D_CHANNEL:-stable}"

# Highest vX.Y.Z tag of the repo; pre-release tags (v2.0.0-rc1) don't count.
latest_release() {
    git ls-remote --tags --refs "$1" 'v*' \
        | sed -n 's#^.*refs/tags/\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$#\1#p' \
        | sort -V | tail -n 1
}

# Everything runs from main(), called on the last line, so that a download cut off
# part-way through `curl | bash` runs nothing at all.
main() {
    echo "[aw5d-lcd] installing from ${REPO_URL}"

    if ! command -v git >/dev/null 2>&1; then
        echo "[aw5d-lcd] error: 'git' is required (it ships on Bazzite). Install it, or" >&2
        echo "           clone the repo manually and run ./install.sh" >&2
        exit 1
    fi

    case "${CHANNEL}" in
        stable|main) ;;
        *) echo "[aw5d-lcd] error: unknown AW5D_CHANNEL '${CHANNEL}'; use stable or main" >&2
           exit 1 ;;
    esac

    local version="main" remote="${REPO_URL}"
    if [ -d "${SRC_DIR}/.git" ]; then
        local changes commits
        # A checkout is on main or on a release tag, so "local" means in neither.
        changes="$(git -C "${SRC_DIR}" status --porcelain)"
        commits="$(git -C "${SRC_DIR}" rev-list HEAD --not --remotes --tags)"
        if [ -n "${changes}${commits}" ]; then
            echo "[aw5d-lcd] error: ${SRC_DIR} has local changes or commits, which updating" >&2
            echo "           would discard. Move them elsewhere first, then retry." >&2
            exit 1
        fi
        remote="$(git -C "${SRC_DIR}" remote get-url origin)"
    elif [ -d "${SRC_DIR}" ] && [ -n "$(ls -A "${SRC_DIR}")" ]; then
        echo "[aw5d-lcd] error: ${SRC_DIR} already exists and is not an empty directory" >&2
        exit 1
    fi

    if [ "${CHANNEL}" = stable ]; then
        version="$(latest_release "${remote}")"
        if [ -z "${version}" ]; then
            echo "[aw5d-lcd] error: no release found; set AW5D_CHANNEL=main to install main" >&2
            exit 1
        fi
    fi

    if [ -d "${SRC_DIR}/.git" ]; then
        echo "[aw5d-lcd] updating existing checkout in ${SRC_DIR} to ${version}"
        local from="refs/heads/main" to="refs/remotes/origin/main"
        if [ "${CHANNEL}" = stable ]; then
            from="refs/tags/${version}"
            to="${from}"
        fi
        git -C "${SRC_DIR}" fetch --depth 1 -q origin "+${from}:${to}"
        git -C "${SRC_DIR}" reset --hard -q "${to}"
    else
        echo "[aw5d-lcd] fetching ${version}"
        git -c advice.detachedHead=false clone --depth 1 -q --branch "${version}" \
            "${REPO_URL}" "${SRC_DIR}"
    fi

    exec bash "${SRC_DIR}/install.sh" "$@"
}

main "$@"
