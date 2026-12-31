#!/usr/bin/env python3
"""
aw5d-lcd — drive the iBUYPOWER AW5D AIO cooler's round LCD from Linux.

The AW5D liquid cooler (USB ``3402:0407`` or ``3402:0406``) exposes its round display as a plain
USB-HID device that binds to ``hid-generic`` at ``/dev/hidrawN``.  The stock
"digital gauge" theme (big temperature number, spinning fan, coloured arc/bars)
is drawn and *animated by the cooler's own firmware* — the host does not stream
an image for it.  All the host has to do is push **one 64-byte HID output report
(report id 0x10)** roughly once per second with the live CPU stats:

    offset  0     1     2      3       4       5     6 7 8   9    10      11      12
    value   0x10  0x08  USAGE  MHz_HI  MHz_LO  TEMP  0 0 0   arc  clkbar  usebar  0xF0/F9

    byte 2      = CPU usage %                 (0-100)
    bytes 3-4   = average CPU clock in MHz     (big-endian uint16)   -> exact
    byte 5      = CPU temperature in °C        (integer)             -> exact
    byte 9      = top blue arc level    (cosmetic, tracks temperature)
    byte 10     = orange clock-bar level (cosmetic, tracks clock)
    byte 11     = green usage-bar level  (cosmetic, tracks usage)
    byte 12     = 0xF0 normal / 0xF9 under high load (styling flag)
    bytes 13-63 = 0x00 padding

That is the ``3402:0407``.  The ``3402:0406`` takes the same readings in a different
shape: five pages of HID feature report 0x07 (see ``build_pages``).

There is **no handshake / wake / init packet** — open the hidraw node and write.
(Confirmed by capturing the vendor helper's full connect sequence: the only
device I/O is a single ``write()`` of this report, repeated ~1/sec.)

This is a clean-room reimplementation from observed hardware behaviour, written
for interoperability.  It ships no vendor code.  See RESEARCH.md.

Authored by Anthropic's Claude (Claude Code) working with Clay Gorman, who owns
the hardware, reverse-engineered the protocol, and tested it on the real device.
See the "Authorship & AI disclosure" section of the README.

Requires only the Python 3 standard library.  Reads sensors from sysfs
(``k10temp`` for CPU temperature, ``/proc/stat`` for usage, ``cpufreq`` for
clock) so it needs no external tools.  The hidraw node must be writable by the
running user (see udev/99-aw5d-lcd.rules).
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import glob
import math
import os
import re
import signal
import stat
import sys
import time

VENDOR_ID = 0x3402
# 0407 ("CoolerMaster") is the unit the 0x10 protocol was captured from.  0406 ("Levelplay")
# is a different design with its own protocol (see build_pages).  Keep in step with udev/99-aw5d-lcd.rules, which grants access by ID.
CONFIRMED_PID = 0x0407
PRODUCT_IDS = (0x0407, 0x0406)
DEVICE_IDS = " or ".join(f"{VENDOR_ID:04x}:{pid:04x}" for pid in PRODUCT_IDS)  # for messages

REPORT_ID = 0x10
REPORT_LEN = 64  # report id + 63 payload bytes

PAGE_REPORT_ID = 0x07  # 0406: feature report, sent as five pages
PAGE_GAP = 0.015       # seconds between those pages

# The two protocols
STATUS_REPORT = "output report 0x10"
PAGED_REPORT = "feature report 0x07"

__version__ = "1.3.1"
REPO_URL = "https://github.com/claygorman/aw5d-linux"
CHANNELS = ("stable", "main")  # what self-update installs: the latest release, or main

# The cooler's firmware re-renders the gauge at ~1 Hz, so ~1s is the natural cadence.
DEFAULT_INTERVAL = 1.0
MIN_USEFUL_INTERVAL = 0.5  # below this, pushing adds USB/CPU traffic with no visible gain
MIN_INTERVAL = 0.05        # hard floor to avoid a busy loop
MAX_INTERVAL = 3600.0      # hard ceiling; also catches "inf", which time.sleep() rejects

SENSOR_RETRY = 10.0        # seconds between searches while no temperature sensor exists

# Kernel filesystem roots (module-level so the tests can point them at a fake tree).
SYSFS = "/sys"
PROCFS = "/proc"

# --------------------------------------------------------------------------- #
# Kernel file access
# --------------------------------------------------------------------------- #

_open_fds: dict[str, int] = {}


def _read_once(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _read_live(path: str) -> bytes:
    """Read the start of a sysfs/procfs file, keeping it open between calls.

    Reading at offset 0 makes the kernel regenerate the value, so sampling costs
    one syscall per file rather than open + fstat + read + close.  It is also
    safer: an open fd stays tied to the sensor it was opened on.  If that sensor
    goes away the read fails, instead of silently returning whichever chip has
    since been given the same hwmonN number.
    """
    fd = _open_fds.get(path)
    if fd is None:
        fd = _open_fds[path] = os.open(path, os.O_RDONLY)
    try:
        return os.pread(fd, 512, 0)
    except OSError:
        os.close(_open_fds.pop(path))
        raise

# --------------------------------------------------------------------------- #
# Device discovery
# --------------------------------------------------------------------------- #

_HID_ID_RE = re.compile(r"HID_ID=[0-9A-Fa-f]+:0*([0-9A-Fa-f]+):0*([0-9A-Fa-f]+)")


def _hid_ids(uevent: str) -> tuple[int, int] | None:
    """Return (vendor, product) from a HID device's ``uevent`` file, if it is one."""
    try:
        # Decode leniently: HID_NAME is free text from *any* attached HID device,
        # and one badly encoded name must not take the driver down.
        data = _read_once(uevent).decode("ascii", "replace")
    except OSError:
        return None
    m = _HID_ID_RE.search(data)
    return (int(m.group(1), 16), int(m.group(2), 16)) if m else None


def _writable_reports(descriptor: bytes) -> set[tuple[str, int, int]]:
    """Return the (kind, usage page, report ID) of each output/feature report declared."""
    found = set()
    page = report_id = i = 0
    while i < len(descriptor):
        prefix = descriptor[i]
        if prefix == 0xFE:  # long item: its data length is in the next byte
            i += 3 + (descriptor[i + 1] if i + 1 < len(descriptor) else 0)
            continue
        size = (0, 1, 2, 4)[prefix & 3]
        value = int.from_bytes(descriptor[i + 1:i + 1 + size], "little")
        tag = prefix & 0xFC
        if tag == 0x04:
            page = value
        elif tag == 0x84:
            report_id = value
        elif tag == 0x90:
            found.add(("output", page, report_id))
        elif tag == 0xB0:
            found.add(("feature", page, report_id))
        i += 1 + size
    return found


def _device_reports(hid_dir: str) -> set[tuple[str, int, int]]:
    try:
        return _writable_reports(_read_once(os.path.join(hid_dir, "report_descriptor")))
    except OSError:
        return set()


def _choose_protocol(hid_dir: str, pid: int) -> str | None:
    """Return which protocol this device speaks, or None if it is neither.

    Variants can be a different design behind the same vendor ID, so ask the device:
    nothing is sent to it unless its report descriptor declares the report we would send
    (the unit the 0x10 protocol was captured from is taken as read).
    """
    if pid == CONFIRMED_PID:
        return STATUS_REPORT
    reports = _device_reports(hid_dir)
    if ("feature", 0xFF01, PAGE_REPORT_ID) in reports:
        return PAGED_REPORT
    if any(kind == "output" and rid == REPORT_ID for kind, _, rid in reports):
        return STATUS_REPORT
    return None


def find_hidraw() -> str | None:
    """Return ``/dev/hidrawN`` for the first HID node that is a supported cooler's display."""
    for path in sorted(glob.glob(f"{SYSFS}/class/hidraw/hidraw*")):
        hid_dir = os.path.join(path, "device")
        ids = _hid_ids(os.path.join(hid_dir, "uevent"))
        if not ids or ids[0] != VENDOR_ID or ids[1] not in PRODUCT_IDS:
            continue
        # 0406 also has a keyboard interface.  The display is the one with a writable
        # report on a vendor-defined usage page.
        if ids[1] == CONFIRMED_PID or any(
                page >= 0xFF00 for _, page, _ in _device_reports(hid_dir)):
            return "/dev/" + os.path.basename(path)
    return None


# --------------------------------------------------------------------------- #
# Sensors (sysfs only — no external binaries)
# --------------------------------------------------------------------------- #

# hwmon driver names that expose the CPU package/Tctl temperature, in order of
# preference for an AMD Ryzen box (this cooler ships on AMD builds).
_CPU_HWMON_NAMES = ("k10temp", "zenpower", "coretemp", "cpu_thermal")
# label substrings that identify the "whole CPU" temperature within that chip
_CPU_TEMP_LABELS = ("tctl", "tdie", "package", "cpu")


def find_cpu_temp_input() -> str | None:
    """Locate the sysfs ``tempN_input`` for the CPU package temperature."""
    for name_pref in _CPU_HWMON_NAMES:
        for hw in sorted(glob.glob(f"{SYSFS}/class/hwmon/hwmon*")):
            try:
                if _read_once(os.path.join(hw, "name")).strip() != name_pref.encode():
                    continue
            except OSError:
                continue
            # Prefer an input whose label matches a "whole CPU" temperature.
            for label_path in sorted(glob.glob(os.path.join(hw, "temp*_label"))):
                try:
                    label = _read_once(label_path).decode("ascii", "replace").lower()
                except OSError:
                    continue
                if any(key in label for key in _CPU_TEMP_LABELS):
                    inp = label_path.replace("_label", "_input")
                    if os.path.exists(inp):
                        return inp
            # Fall back to temp1_input (Tctl on k10temp).
            inp = os.path.join(hw, "temp1_input")
            if os.path.exists(inp):
                return inp
    return None


def read_temp_c(path: str) -> float:
    return int(_read_live(path)) / 1000.0


def read_cpu_times() -> tuple[int, int]:
    """Return (total_jiffies, idle_jiffies) from the aggregate ``/proc/stat`` line."""
    fields = _read_live(f"{PROCFS}/stat").split(b"\n", 1)[0].split()
    # user nice system idle iowait irq softirq steal [guest guest_nice]
    # The guest fields are dropped: the kernel already counts them in user/nice,
    # so including them would overstate usage while a VM is running.
    vals = [int(x) for x in fields[1:9]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


def cpu_usage_pct(prev: tuple[int, int], now: tuple[int, int]) -> float:
    dtotal = now[0] - prev[0]
    didle = now[1] - prev[1]
    if dtotal <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * (dtotal - didle) / dtotal))


_freq_paths: list[str] = []


def read_avg_mhz() -> int:
    """Average current core clock across all CPUs, in MHz (0 if unavailable)."""
    global _freq_paths
    if not _freq_paths:
        _freq_paths = glob.glob(
            f"{SYSFS}/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")
    freqs = []
    for path in _freq_paths:
        try:
            freqs.append(int(_read_live(path)))
        except (OSError, ValueError):  # e.g. a core that is offline
            pass
    if freqs:
        return int(round(sum(freqs) / len(freqs) / 1000.0))  # kHz -> MHz

    # No cpufreq driver (some VMs/kernels/BIOS settings), or it was just swapped
    # out: search again next time, and use /proc/cpuinfo meanwhile (x86 only).
    _freq_paths = []
    try:
        mhz = [float(x) for x in
               re.findall(rb"^cpu MHz\s*:\s*([\d.]+)", _read_once(f"{PROCFS}/cpuinfo"), re.M)]
    except (OSError, ValueError):
        return 0
    return int(round(sum(mhz) / len(mhz))) if mhz else 0


# --------------------------------------------------------------------------- #
# Packet
# --------------------------------------------------------------------------- #


def build_packet(usage: float, mhz: int, temp: float) -> bytes:
    """Build the 64-byte report-0x10 frame from live CPU stats.

    The three real readouts — usage% (byte2), MHz (bytes3-4, big-endian) and
    temperature °C (byte5) — are exact.  bytes 9/10/11/12 are cosmetic gauge
    levels/flags; the firmware eases them, so best-fit values look correct.
    """
    u = max(0, min(100, int(round(usage))))
    m = max(0, min(0xFFFF, int(round(mhz))))
    t = max(0, min(0xFF, int(round(temp))))

    arc = max(0, min(0x1F, t // 7))                 # byte9  blue temperature arc
    clk_bar = 0x07 if u >= 40 else 0x05             # byte10 orange clock bar
    use_bar = max(0x02, min(0x0C, 2 + u // 12))     # byte11 green usage bar
    flag = 0xF9 if (t >= 80 or u >= 90) else 0xF0   # byte12 high-load styling flag

    pkt = bytearray(REPORT_LEN)
    pkt[0] = REPORT_ID
    pkt[1] = 0x08
    pkt[2] = u
    pkt[3] = (m >> 8) & 0xFF
    pkt[4] = m & 0xFF
    pkt[5] = t
    # bytes 6-8 stay 0
    pkt[9] = arc
    pkt[10] = clk_bar
    pkt[11] = use_bar
    pkt[12] = flag
    return bytes(pkt)


# The reading at which a gauge is empty and full; these are the vendor app's own scales.
TEMP_RANGE = (20.0, 90.0)       # C, blue arc
CLOCK_RANGE = (800.0, 5000.0)   # MHz, orange bar


def _notches(value: float, low: float, high: float, notches: int) -> int:
    """Scale *value* within low..high to a gauge level of 0..notches."""
    return max(0, min(notches, int(round((value - low) / (high - low) * notches))))


def build_pages(usage: float, mhz: int, temp: float,
                temp_range=TEMP_RANGE, clock_range=CLOCK_RANGE) -> list[bytes]:
    """Build the five report-0x07 pages that make up one refresh of a 3402:0406.

    Byte 1 is the page number.  Numbers are sent as one decimal digit per byte (the panel
    reads the low nibble), so temperature and usage stop at 99.  The gauges and the fan
    icon are cosmetic: the gauge scales match the vendor app, and the temperature and clock
    ones can be changed (see ``_env_range``).  The fan icon's is our own.
    """
    u = max(0, min(100, int(round(usage))))
    m = max(0, min(9999, int(round(mhz))))
    t = max(0, min(99, int(round(temp))))
    load = min(u, 99)

    pages = [bytearray(REPORT_LEN) for _ in range(5)]
    for n, page in enumerate(pages):
        page[0], page[1] = PAGE_REPORT_ID, n

    pages[0][3], pages[0][4] = divmod(t, 10)         # temperature: the big number
    pages[0][5] = (load // 10) << 4                  # copy of the usage tens digit
    pages[0][7] = _notches(t, *temp_range, 12)       # blue arc
    pages[1][3], pages[1][4] = divmod(load, 10)      # usage %
    pages[1][6] = _notches(u, 0, 100, 6)             # green usage bar
    pages[1][7] = 0x01                               # constant, meaning unknown
    pages[2][3], pages[2][4] = 0x02, 0x04            # constants, meaning unknown
    pages[3][2:6] = bytes(int(d) for d in f"{m:04d}")  # clock, MHz
    pages[3][6] = _notches(m, *clock_range, 9)       # orange clock bar
    pages[4][3], pages[4][4] = 0x09, 0x09            # constants, meaning unknown
    pages[4][6] = min(4, 1 + u // 25)                # fan icon speed, 1 (slow) to 4 (fast)
    return [bytes(page) for page in pages]


def build_frames(protocol: str, usage: float, mhz: int, temp: float,
                 temp_range=TEMP_RANGE, clock_range=CLOCK_RANGE) -> list[bytes]:
    """Build everything that has to be sent for one refresh.

    The ranges only apply to the paged protocol: how the 0407's gauge bytes map to what its
    panel draws isn't known well enough to scale them.
    """
    if protocol == PAGED_REPORT:
        return build_pages(usage, mhz, temp, temp_range, clock_range)
    return [build_packet(usage, mhz, temp)]


# --------------------------------------------------------------------------- #
# Driver loop
# --------------------------------------------------------------------------- #


class Stop(Exception):
    pass


def _install_signal_handlers() -> None:
    def handler(signum, frame):
        raise Stop()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def device_protocol(path: str) -> str:
    """Return the protocol of the cooler at *path*; raise OSError if it isn't one.

    hidrawN numbers move between boots and replugs, so a fixed ``--device`` can end
    up naming a keyboard, and a typo can name any file at all.  Refuse those rather
    than write to them.  Other products from the same vendor are allowed if they
    declare a report we know, so that untested AW5 variants can be tried.
    """
    st = os.stat(path)
    ids = None
    if stat.S_ISCHR(st.st_mode):
        hid_dir = f"{SYSFS}/dev/char/{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}/device"
        ids = _hid_ids(f"{hid_dir}/uevent")
    if ids is None:
        raise OSError(errno.ENODEV, "not a hidraw device, refusing to write to it")
    name = f"{ids[0]:04x}:{ids[1]:04x}"
    if ids[0] != VENDOR_ID:
        raise OSError(errno.ENODEV, f"HID device {name} is not an AW5 cooler "
                                    f"(vendor {VENDOR_ID:04x}), refusing to write to it")
    protocol = _choose_protocol(hid_dir, ids[1])
    if protocol is None:
        raise OSError(errno.ENOTSUP, f"this interface of {name} accepts no display report "
                                     "known to this driver, refusing to write to it")
    if ids[1] not in PRODUCT_IDS:
        log(f"NOTE: {name} is an untested variant")
    return protocol


def open_device(path: str) -> tuple[int, str]:
    """Open the cooler at *path*, returning (fd, protocol)."""
    protocol = device_protocol(path)
    return os.open(path, os.O_RDWR if protocol == PAGED_REPORT else os.O_WRONLY), protocol


def send_frames(fd: int, protocol: str, frames: list[bytes]) -> None:
    """Send one refresh, as built by :func:`build_frames`."""
    if protocol == STATUS_REPORT:
        os.write(fd, frames[0])
        return
    for n, frame in enumerate(frames):
        if n:
            time.sleep(PAGE_GAP)
        # HIDIOCSFEATURE(len) from <linux/hidraw.h>: _IOC(READ|WRITE, 'H', 0x06, len)
        fcntl.ioctl(fd, 0xC0004806 | len(frame) << 16, frame)


def log(msg: str, *, verbose: bool = True) -> None:
    if verbose:
        print(f"[aw5d-lcd] {msg}", flush=True)


def _checked_interval(interval: float) -> float:
    """Return a usable interval, warning if *interval* had to be changed or is wasteful."""
    if interval != interval:  # NaN compares false with everything, so test it first
        log(f"WARNING: interval is not a number; using {DEFAULT_INTERVAL}s")
        return DEFAULT_INTERVAL
    if interval < MIN_INTERVAL:
        log(f"WARNING: interval {interval}s is too low; clamping to {MIN_INTERVAL}s "
            "(0 would busy-loop the CPU)")
        return MIN_INTERVAL
    if interval > MAX_INTERVAL:
        log(f"WARNING: interval {interval}s is too high; clamping to {MAX_INTERVAL}s")
        return MAX_INTERVAL
    if interval < MIN_USEFUL_INTERVAL:
        log(f"NOTE: interval {interval}s is below the panel's ~1 Hz refresh — this adds "
            "USB/CPU traffic with no visible benefit. ~1s is ideal; 2-5s is fine and lighter.")
    return interval


def run(args: argparse.Namespace) -> int:
    interval = _checked_interval(args.interval)
    temp_range = _env_range("TEMP", TEMP_RANGE)
    clock_range = _env_range("CLOCK", CLOCK_RANGE)

    fd = -1
    protocol = STATUS_REPORT
    prev_times = (0, 0)
    temp_input = args.temp_input
    next_search = 0.0  # time.monotonic() after which to look for a sensor again
    last_problem = None

    def problem(msg: str) -> None:
        """Log a failure once, not on every retry (a missing cooler can last for days)."""
        nonlocal last_problem
        if msg != last_problem:
            log(msg)
            last_problem = msg

    def close_fd():
        nonlocal fd
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = -1

    def read_temp() -> float:
        """CPU temperature, or 0 while the machine has no sensor we recognise."""
        nonlocal temp_input, next_search
        if not temp_input and time.monotonic() >= next_search:
            # Search repeatedly: at boot this can start before k10temp has loaded.
            first = next_search == 0.0
            next_search = time.monotonic() + SENSOR_RETRY
            temp_input = find_cpu_temp_input()
            if temp_input:
                log(f"temperature sensor: {temp_input}")
            elif first:
                log("WARNING: no CPU temperature sensor found "
                    f"({'/'.join(_CPU_HWMON_NAMES)}); temperature will read 0 until one appears")
        if not temp_input:
            return 0.0
        try:
            return read_temp_c(temp_input)
        except (OSError, ValueError):
            if not args.temp_input:
                # hwmonN can be renumbered (driver reload, suspend/resume): search again.
                temp_input = None
                next_search = 0.0
            raise

    def one_cycle() -> bool:
        """Read sensors + send one frame. Returns True iff a frame was sent (or dry-run).

        A transient sensor error just skips this frame (the daemon must survive
        e.g. hwmon renumbering on suspend/resume) rather than crashing.
        """
        nonlocal prev_times, fd, protocol, last_problem
        try:
            now_times = read_cpu_times()
            usage = cpu_usage_pct(prev_times, now_times)
            prev_times = now_times
            mhz = read_avg_mhz()
            temp = read_temp()
        except (OSError, ValueError, IndexError) as exc:
            problem(f"sensor read failed ({exc}); skipping frames until it recovers")
            return False
        if fd < 0:
            dev_path = args.device or find_hidraw()
            if not dev_path and not args.dry_run:
                problem(f"device {DEVICE_IDS} not found; will keep looking")
                return False
            try:
                if args.dry_run:  # only look, to show what this cooler would be sent
                    protocol = device_protocol(dev_path) if dev_path else STATUS_REPORT
                else:
                    fd, protocol = open_device(dev_path)
                    log(f"opened {dev_path} ({protocol})")
                    if protocol != PAGED_REPORT and (temp_range, clock_range) != (TEMP_RANGE,
                                                                                  CLOCK_RANGE):
                        log("NOTE: the AW5D_TEMP_* and AW5D_CLOCK_* gauge ranges have no effect "
                            "on this cooler model yet")
            except OSError as exc:
                problem(f"cannot open {dev_path}: {exc}")
                return False
        frames = build_frames(protocol, usage, mhz, temp, temp_range, clock_range)
        if args.verbose or args.dry_run:
            log(f"usage={usage:5.1f}%  mhz={mhz:5d}  temp={temp:5.1f}C  ->  "
                + " | ".join(frame.rstrip(b"\0").hex(" ") for frame in frames))
        if args.dry_run:
            return True
        try:
            send_frames(fd, protocol, frames)
        except OSError as exc:
            problem(f"write failed ({exc}); will reopen device")
            close_fd()
            return False
        last_problem = None
        return True

    rc = 0
    backoff = 1.0
    try:
        _install_signal_handlers()
        # Seed a first /proc/stat sample so usage is meaningful (tolerate a bad read).
        try:
            prev_times = read_cpu_times()
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(min(0.25, interval))

        if args.once:
            rc = 0 if one_cycle() else 1  # exactly one attempt, then exit (never hangs)
        else:
            while True:
                if one_cycle():
                    backoff = 1.0
                    time.sleep(interval)
                else:
                    time.sleep(backoff)  # back off on device-missing / read / write errors
                    backoff = min(backoff * 2, 15.0)
    except Stop:
        log("stopping")
    finally:
        # Ignore further signals so cleanup can't be interrupted into a traceback.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        close_fd()
    return rc


def _env_interval() -> float:
    """Frame interval default, overridable via the ``AW5D_INTERVAL`` env var."""
    raw = os.environ.get("AW5D_INTERVAL")
    if raw is None:
        return DEFAULT_INTERVAL
    try:
        return float(raw)
    except ValueError:
        if raw.strip():
            print(f"[aw5d-lcd] WARNING: AW5D_INTERVAL={raw!r} is not a number; "
                  f"using {DEFAULT_INTERVAL}s", file=sys.stderr)
        return DEFAULT_INTERVAL


def _env_range(name: str, default):
    """Gauge range from ``AW5D_<name>_MIN`` / ``_MAX``; either may be left out."""
    ends = []
    for end, fallback in zip(("MIN", "MAX"), default):
        var = f"AW5D_{name}_{end}"
        raw = os.environ.get(var, "").strip()
        try:
            value = float(raw) if raw else fallback
        except ValueError:
            value = math.nan
        if not math.isfinite(value):
            log(f"WARNING: {var}={raw!r} is not a number; "
                f"using {default[0]:g} to {default[1]:g} for this gauge")
            return default
        ends.append(value)
    if ends[0] >= ends[1]:
        log(f"WARNING: AW5D_{name}_MIN ({ends[0]:g}) must be below AW5D_{name}_MAX ({ends[1]:g}); "
            f"using {default[0]:g} to {default[1]:g} for this gauge")
        return default
    return tuple(ends)


def _try_temp(path: str) -> str:
    """Describe the current reading of *path* (the diagnostics must never crash on it)."""
    try:
        return f"{read_temp_c(path):.1f} C"
    except (OSError, ValueError) as exc:
        return f"UNREADABLE ({exc})"


def _check(label: str, state, detail: str = "", hint: str = "") -> bool:
    """Print one doctor line. state: True=OK, None=WARN, False=FAIL. Returns state is not False."""
    mark = {True: "OK  ", None: "WARN", False: "FAIL"}[state]
    print(f"[{mark}] {label}" + (f": {detail}" if detail else ""))
    if hint and state is not True:
        print(f"       -> {hint}")
    return state is not False


def doctor() -> int:
    """Run diagnostics and print a pass/fail report. Exit 1 if a critical check fails."""
    import shutil
    import subprocess

    print("aw5d-lcd doctor\n")
    ok = True

    py = ".".join(str(n) for n in sys.version_info[:3])
    _check("python >= 3.8", True if sys.version_info >= (3, 8) else None,
           f"{py} on {sys.platform}",
           "the driver needs Python 3.8+ (uses bytes.hex separator); please upgrade")

    protocol = STATUS_REPORT
    dev = find_hidraw()
    ok &= _check(f"cooler HID device {DEVICE_IDS}", dev is not None,
                 dev or "NOT FOUND",
                 "is the cooler's USB header plugged in? check `lsusb | grep -i 3402`")

    if dev is not None:
        try:
            protocol = device_protocol(dev)
            _check("display protocol", True, protocol)
        except OSError as exc:
            ok &= _check("display protocol", False, str(exc), "nothing will be sent to it")
        writable = os.access(dev, os.W_OK)
        ok &= _check(f"{dev} writable", writable, "yes" if writable else "PERMISSION DENIED",
                     f"install the udev rule (udev/99-aw5d-lcd.rules) or: sudo chmod 0666 {dev}")

    temp_input = find_cpu_temp_input()
    temp = 0.0
    if temp_input:
        try:
            temp = read_temp_c(temp_input)
            readable = True
        except (OSError, ValueError):
            readable = None
        _check("CPU temperature sensor", readable, f"{temp_input} = {_try_temp(temp_input)}",
               "the driver skips frames while this fails; try --temp-input with another sensor")
    else:
        _check("CPU temperature sensor", None, "not found",
               f"no {'/'.join(_CPU_HWMON_NAMES)}; temp will read 0. Override with --temp-input")

    mhz = read_avg_mhz()
    _check("CPU frequency", True if mhz > 0 else None,
           f"{mhz} MHz" if mhz else "unavailable (MHz will read 0; cosmetic)")

    try:
        read_cpu_times()
        _check("CPU usage (/proc/stat)", True, "readable")
    except (OSError, ValueError, IndexError):
        _check("CPU usage (/proc/stat)", None, "unreadable (no frames will be sent)")

    for frame in build_frames(protocol, 0.0, mhz, temp):
        print(f"[INFO] sample frame: {frame[:13].hex(' ')}")

    try:
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        state = subprocess.run(["systemctl", "--user", "is-active", "aw5d-lcd.service"],
                               capture_output=True, text=True, env=env).stdout.strip()
        _check("systemd service aw5d-lcd", True if state == "active" else None,
               state or "not installed",
               "start it with `systemctl --user start aw5d-lcd`, or run the driver directly")
    except OSError:
        _check("systemd service aw5d-lcd", None, "systemctl not available",
               "without systemd, start `aw5d-lcd` from your init system or desktop autostart")

    launcher = shutil.which("aw5d-lcd")
    _check("aw5d-lcd command on PATH", True if launcher else None, launcher or "not found",
           "run install.sh to create ~/.local/bin/aw5d-lcd, and ensure ~/.local/bin is on your PATH")

    print()
    if ok:
        print("=> all critical checks passed; the LCD should be drivable.")
        return 0
    print("=> critical checks FAILED (see the FAIL line(s) above).")
    return 1


def _latest_release(remote: str, cwd=None):
    """Highest ``vX.Y.Z`` tag of *remote*, or None. Pre-release tags (``v2.0.0-rc1``) don't count."""
    import subprocess
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", remote, "v*"], cwd=cwd,
                         stdout=subprocess.PIPE, check=True).stdout.decode()
    versions = re.findall(r"refs/tags/v(\d+)\.(\d+)\.(\d+)$", out, re.MULTILINE)
    if not versions:
        return None
    return "v" + ".".join(max(versions, key=lambda v: tuple(map(int, v))))


def self_update(channel: str = "stable") -> int:
    """Manually update, then reinstall + restart the service.

    *channel* is ``stable`` (the latest release) or ``main`` (unreleased development code).

    Runs ONLY when you invoke ``aw5d-lcd self-update`` — nothing here is automatic.
    Refreshes a shallow git checkout (``~/.local/share/aw5d-lcd-src``, override with
    ``AW5D_SRC_DIR``) and re-runs its ``install.sh``.  Never deletes a directory it
    did not create, and never discards local changes.
    """
    import shutil
    import subprocess

    if not shutil.which("git"):
        raw = REPO_URL.replace("github.com", "raw.githubusercontent.com")
        print("[aw5d-lcd] self-update needs 'git'. Or re-run the installer:\n"
              f"  curl -fsSL {raw}/main/bootstrap.sh | bash", file=sys.stderr)
        return 1

    if channel not in CHANNELS:
        print(f"[aw5d-lcd] unknown AW5D_CHANNEL {channel!r}; use {' or '.join(CHANNELS)}",
              file=sys.stderr)
        return 1

    src = os.environ.get("AW5D_SRC_DIR") or os.path.expanduser("~/.local/share/aw5d-lcd-src")
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        existing = os.path.isdir(os.path.join(src, ".git"))
        if existing:
            # A checkout is on main or on a release tag, so "local" means in neither.
            for query in (["status", "--porcelain"],
                          ["rev-list", "HEAD", "--not", "--remotes", "--tags"]):
                if subprocess.run(["git", "-C", src] + query,
                                  stdout=subprocess.PIPE, check=True).stdout:
                    print(f"[aw5d-lcd] {src} has local changes or commits, which updating would\n"
                          "           discard. Move them elsewhere first, then retry.",
                          file=sys.stderr)
                    return 1
        elif os.path.isdir(src) and os.listdir(src):
            print(f"[aw5d-lcd] {src} already exists and is not an empty directory", file=sys.stderr)
            return 1

        version = "main"
        if channel == "stable":
            version = _latest_release("origin", src) if existing else _latest_release(REPO_URL)
            if not version:
                print("[aw5d-lcd] no release found; try: aw5d-lcd self-update --channel main",
                      file=sys.stderr)
                return 1

        if existing:
            print(f"[aw5d-lcd] updating {src} to {version}")
            ref = f"refs/tags/{version}" if channel == "stable" else "refs/remotes/origin/main"
            remote_ref = ref if channel == "stable" else "refs/heads/main"
            subprocess.run(["git", "-C", src, "fetch", "--depth", "1", "-q", "origin",
                            f"+{remote_ref}:{ref}"], check=True)
            subprocess.run(["git", "-C", src, "reset", "--hard", "-q", ref], check=True)
        else:
            print(f"[aw5d-lcd] cloning {REPO_URL} ({version}) -> {src}")
            subprocess.run(["git", "-c", "advice.detachedHead=false", "clone", "--depth", "1", "-q",
                            "--branch", version, REPO_URL, src], check=True)

        print("[aw5d-lcd] running installer")
        subprocess.run(["bash", os.path.join(src, "install.sh")], env=env, check=True)
        # Restart so the running service picks up the new code (install.sh won't restart an
        # already-active unit). Don't claim success if this fails — the old code keeps running.
        restart = subprocess.run(["systemctl", "--user", "restart", "aw5d-lcd.service"], env=env)
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"[aw5d-lcd] self-update failed: {exc}", file=sys.stderr)
        return 1

    if restart.returncode != 0:
        print("[aw5d-lcd] files updated, but the service restart FAILED — the running daemon may\n"
              "           still be on the old code. Restart it: systemctl --user restart aw5d-lcd",
              file=sys.stderr)
        return 1
    print(f"[aw5d-lcd] now on {version}. (manual only — aw5d-lcd never auto-updates.)")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="aw5d-lcd",
        description="Drive the iBUYPOWER AW5D cooler LCD from Linux (stock CPU gauge).",
    )
    p.add_argument("command", nargs="?",
                   choices=("run", "doctor", "list", "self-update"), default="run",
                   help="run (default) | doctor | list | self-update (manual update)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-i", "--interval", type=float, default=_env_interval(), metavar="SECONDS",
                   help="seconds between frames (default: 1.0, or $AW5D_INTERVAL). The panel "
                        "refreshes ~1 Hz; values below ~0.5s add traffic with no visible benefit.")
    p.add_argument("-d", "--device", metavar="PATH",
                   help=f"hidraw node to use (default: auto-detect {DEVICE_IDS})")
    p.add_argument("--temp-input", metavar="PATH",
                   help="override the CPU temperature sysfs tempN_input path")
    p.add_argument("--channel", choices=CHANNELS,
                   default=os.environ.get("AW5D_CHANNEL") or "stable",
                   help="what self-update installs: stable = latest release (default, or "
                        "$AW5D_CHANNEL), main = unreleased development code")
    p.add_argument("--once", action="store_true",
                   help="send a single frame and exit (for testing)")
    p.add_argument("--dry-run", action="store_true",
                   help="compute and print packets but do not write to the device")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="print each frame's values and bytes")
    p.add_argument("--list", action="store_true",
                   help="list the detected device + sensors, then exit")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.command == "self-update":
        return self_update(args.channel)
    if args.command == "doctor":
        return doctor()
    if args.command == "list" or args.list:
        dev = find_hidraw()
        temp_input = find_cpu_temp_input()
        print(f"device       : {dev or 'NOT FOUND'}  ({DEVICE_IDS})")
        print(f"temp sensor  : {temp_input or 'NOT FOUND'}")
        if temp_input:
            print(f"  current    : {_try_temp(temp_input)}")
        print(f"avg cpu mhz  : {read_avg_mhz()}")
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
