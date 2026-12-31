# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.3.1] - 2026-12-31

### Changed
- **The `3402:0406` gauges use the official scales by default**: 20 to 90 °C for the temperature
  arc and 800 to 5000 MHz for the clock bar, as in the vendor's Nexus 3.1.14 app. Found and tested
  on real hardware by @DragosMocrii (#2). For the old scales, set `AW5D_TEMP_MAX=100`,
  `AW5D_CLOCK_MIN=0` and `AW5D_CLOCK_MAX=6000`.

## [1.3.0] - 2026-12-31

### Added
- **Gauge ranges are configurable** on the `3402:0406`: `AW5D_TEMP_MIN`, `AW5D_TEMP_MAX`,
  `AW5D_CLOCK_MIN` and `AW5D_CLOCK_MAX` set where the temperature arc and clock bar are empty
  and full. The defaults are unchanged. The `3402:0407` ignores them for now.

### Changed
- **`self-update` and `bootstrap.sh` install the latest release** instead of whatever is on
  `main`. Use `self-update --channel main`, or `AW5D_CHANNEL=main` for either, to follow `main`.

## [1.2.0] - 2026-12-31

### Fixed
- **`self-update` and `bootstrap.sh` no longer delete or reset your files.** With `AW5D_SRC_DIR`
  pointing at a directory that wasn't a git checkout, both ran `rm -rf` on it; pointing at a
  checkout with local work, both discarded it. They now stop with an explanation instead.
- **`--device` refuses anything that isn't an AW5-vendor `hidraw` node.** It used to write the
  report to whatever it was given, including ordinary files and other HID devices.
- **Updating by re-running the installer now restarts the service**; it kept running the old code.
- **Temperature stuck at 0 after boot**, when the service started before the sensor driver had
  loaded, and **frames stopping for good after the sensor was renumbered** (driver reload,
  suspend/resume): the sensor is now searched for again in both cases.
- **CPU usage was overstated while a VM was running** (guest time was counted twice).
- An interval of `nan` or `inf` crash-looped the service; a non-numeric `AW5D_INTERVAL` was
  ignored silently and now warns.
- A HID device with an undecodable name crashed the driver.
- `doctor` and `list` crashed if the temperature sensor couldn't be read; `self-update` crashed
  without `systemctl`; a stop signal during startup produced a traceback.
- `install.sh`: failed at the last step when `$USER` was unset; could tie the service to a
  virtualenv's Python that is later deleted. The udev rule now goes in first, so declining the
  password prompt leaves nothing half-installed.
- `bootstrap.sh` runs nothing if its download is cut off part-way.
- udev rule: dropped `TAG+="uaccess"`, which has no effect in a rules file numbered 99.

### Changed
- **About a third of the CPU time per frame** (16 threads): sensor files stay open and are re-read
  in place, instead of being found, opened and closed every second. The service also lets the
  kernel batch its wakeups.
- A failure that persists (such as an unplugged cooler) is logged once, not on every retry.
- The service is sandboxed: no new privileges, no network sockets, no namespaces.
- Re-installing no longer asks for a password if the udev rule is unchanged.

### Added
- **Support for `3402:0406` ("Levelplay") coolers**, which use a different protocol: five pages of
  feature report `0x07`. The driver reads the device's report descriptor to find the display
  interface and choose the protocol, and sends nothing to a device that declares neither.
- Installs on systems without systemd (you start `aw5d-lcd` yourself) and with `doas`.
- Clock speed falls back to `/proc/cpuinfo` without a cpufreq driver; `cpu_thermal` sensors work.
- CI runs on Python 3.8 as well as the latest, and lints the shell scripts.

## [1.1.2] - 2026-07-07

### Fixed
- **`--once` no longer hangs forever** when the cooler isn't found (or a write fails): the
  reconnect path skipped the exit check, so `aw5d-lcd --once` looped instead of exiting. It now
  makes exactly one attempt and exits (0 on success, 1 on failure).
- **A transient sensor error no longer crashes the daemon** — a momentary `OSError`/`IndexError`
  from `k10temp`/`/proc/stat`/`cpufreq` (e.g. hwmon renumbering on suspend/resume) now skips the
  frame and continues instead of taking the process down.
- **`self-update` no longer claims "up to date" when the restart failed** (which left the old
  code running); it reports the failure and exits non-zero.
- **`install.sh`**: `AW5D_BIN_DIR` at a non-writable dir (e.g. `/usr/local/bin`) writes the
  launcher with `sudo` instead of aborting mid-install; a missing systemd `--user` session
  (e.g. `curl|bash` over bare SSH) fails early with a clear message; the unit-render `sed`
  escapes special chars in the Python path; and `--uninstall` also removes
  `~/.config/aw5d-lcd.env` and the bootstrap checkout.
- **`just set-interval`** replaces only the `AW5D_INTERVAL` line instead of truncating the whole
  `~/.config/aw5d-lcd.env` (which destroyed other settings/comments).
- **Clean shutdown**: signals are ignored during cleanup so a SIGTERM at the wrong instant can't
  turn the exit into a traceback.

### Added
- Tests asserting `--once` always terminates (regression guard for the hang).

## [1.1.1] - 2026-07-07

### Fixed
- **`install.sh` infinite recursion** — the installer's shell function was named
  `install`, which shadowed the coreutils `install` command it calls to copy files, so
  it recursed into itself instead of installing (present in v1.0.0 and v1.1.0; the
  installer never actually worked). Renamed the function to `do_install`.

### Added
- CI **installer smoke test** — runs `install.sh` in a sandbox (temp `HOME` + stubbed
  `sudo`/`systemctl`/…) and asserts it completes exactly once, guarding against this
  class of bug (`bash -n` alone can't catch runtime recursion).

## [1.1.0] - 2026-07-07

### Added
- `aw5d-lcd self-update` — a **manual** updater (fetches latest via git, reinstalls,
  restarts the service). Runs only when invoked; nothing auto-updates. `AW5D_SRC_DIR`
  overrides the checkout location.
- An **`aw5d-lcd`** command on `PATH` — the installer creates `~/.local/bin/aw5d-lcd`
  (override the dir with `AW5D_BIN_DIR`), so it's `aw5d-lcd doctor` instead of a long path.
- `doctor` command — diagnoses device presence, hidraw writability, CPU sensors, Python
  version, service state, and whether `aw5d-lcd` is on `PATH`, with fix hints; exits
  non-zero on a critical failure. The first stop for a dark screen.
- Installer **preflight**: detects a Python 3.8+ interpreter (`python3` or `python`), fails
  early with a clear message if missing, and renders the launcher + systemd unit with it
  (robust to non-standard Python locations).
- One-line install via `bootstrap.sh` (`curl … | bash`) — fetches the repo and runs
  `install.sh`; no reboot / no `rpm-ostree` layering needed on Bazzite/atomic.
- Positional commands `run` / `doctor` / `list` / `self-update` and a README **Usage** section.
- Unit test suite (stdlib `unittest`, `tests/`) run in CI — asserts `build_packet` against
  the captured golden packet (byte-for-byte), plus MHz/temp encoding, usage math, env
  parsing, and command wiring. Run with `just test`.
- A `Justfile` (`just install` / `uninstall` / `update` / `doctor` / `test` / `list` /
  `status` / `logs` / `set-interval N`).
- "Updating" guide documenting that the project **never auto-updates** (no background
  updater/timer/cron; the driver makes no network calls while running).

## [1.0.0] - 2026-07-07

Initial public release.

### Added
- Native Linux driver (`aw5d_lcd.py`) for the iBUYPOWER AW5 / AW5D cooler LCD
  (USB HID `3402:0407`) — dependency-free, Python 3 standard library only.
- Stock CPU gauge over HID `report 0x10` (~1 Hz): usage, exact MHz, temperature —
  no vendor software, no handshake.
- Configurable update interval via `--interval` / `AW5D_INTERVAL`
  (`~/.config/aw5d-lcd.env`), with a warning + safe clamp when set too low.
- `--version` flag.
- systemd **user** service (linger-enabled), udev rule, and `install.sh`.
- CI (byte-compile + lint + shell syntax), `CONTRIBUTING.md`, a "new device
  variant" issue form, and `CODEOWNERS`.
- Full reverse-engineering writeup and validated protocol in `RESEARCH.md`.

[Unreleased]: https://github.com/claygorman/aw5d-linux/compare/v1.3.1...HEAD
[1.3.1]: https://github.com/claygorman/aw5d-linux/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/claygorman/aw5d-linux/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/claygorman/aw5d-linux/compare/v1.1.2...v1.2.0
[1.1.2]: https://github.com/claygorman/aw5d-linux/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/claygorman/aw5d-linux/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/claygorman/aw5d-linux/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/claygorman/aw5d-linux/releases/tag/v1.0.0
