"""Unit tests for aw5d_lcd.

No cooler, sensors or root needed, so they run anywhere: the logic tests are pure, and
the hardware-facing ones use a fake /sys + /proc tree in a temp dir. Run with:

    python3 -m unittest discover -s tests        # or: just test
"""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import aw5d_lcd as a  # noqa: E402


class BuildPacketTest(unittest.TestCase):
    def test_golden_idle_packet_matches_captured(self):
        # Captured from the vendor helper at idle (usage 8%, 3753 MHz, 59 C) —
        # see RESEARCH.md. At idle even the cosmetic bytes line up exactly.
        pkt = a.build_packet(8, 3753, 59)
        self.assertEqual(len(pkt), a.REPORT_LEN)
        self.assertEqual(pkt[:13].hex(), "1008080ea93b000000080502f0")
        self.assertEqual(pkt[13:], bytes(a.REPORT_LEN - 13))  # zero-padded tail

    def test_header_and_reserved_bytes(self):
        pkt = a.build_packet(0, 0, 0)
        self.assertEqual(pkt[0], a.REPORT_ID)      # report id 0x10
        self.assertEqual(pkt[1], 0x08)             # constant packet type
        self.assertEqual(pkt[6:9], b"\x00\x00\x00")  # reserved

    def test_usage_is_byte2_rounded_and_clamped(self):
        self.assertEqual(a.build_packet(8, 0, 0)[2], 8)
        self.assertEqual(a.build_packet(8.6, 0, 0)[2], 9)    # rounds
        self.assertEqual(a.build_packet(150, 0, 0)[2], 100)  # clamp high
        self.assertEqual(a.build_packet(-5, 0, 0)[2], 0)     # clamp low

    def test_mhz_is_bytes3_4_big_endian(self):
        # (mhz, hi, lo) — validated against HWiNFO + the on-screen photo in RESEARCH.md
        for mhz, hi, lo in [(3753, 0x0e, 0xa9), (3810, 0x0e, 0xe2),
                            (3697, 0x0e, 0x71), (3963, 0x0f, 0x7b),
                            (4344, 0x10, 0xf8)]:
            pkt = a.build_packet(0, mhz, 0)
            self.assertEqual((pkt[3], pkt[4]), (hi, lo), f"mhz={mhz}")
            self.assertEqual((pkt[3] << 8) | pkt[4], mhz, f"mhz={mhz}")

    def test_mhz_clamped_to_uint16(self):
        pkt = a.build_packet(0, 70000, 0)
        self.assertEqual((pkt[3], pkt[4]), (0xff, 0xff))

    def test_temp_is_byte5_rounded_and_clamped(self):
        self.assertEqual(a.build_packet(0, 0, 59)[5], 59)
        self.assertEqual(a.build_packet(0, 0, 59.6)[5], 60)    # rounds
        self.assertEqual(a.build_packet(0, 0, 300)[5], 0xff)   # clamp

    def test_hot_or_busy_styling_flag(self):
        self.assertEqual(a.build_packet(10, 3000, 50)[12], 0xf0)  # normal
        self.assertEqual(a.build_packet(10, 3000, 83)[12], 0xf9)  # hot (temp >= 80)
        self.assertEqual(a.build_packet(99, 3000, 50)[12], 0xf9)  # busy (usage >= 90)

    def test_all_byte_values_fit_in_a_byte(self):
        for u, m, t in [(0, 0, 0), (100, 65535, 255), (50, 4200, 72), (37, 3333, 61)]:
            for b in a.build_packet(u, m, t):
                self.assertTrue(0 <= b <= 255)


class BuildPagesTest(unittest.TestCase):
    """The 3402:0406 protocol."""

    def test_reference_reading(self):
        # 46 C, 46 %, 2468 MHz: a reading documented as shown correctly by a real panel,
        # with 4 blue, 3 green and 4 orange bars lit.
        pages = a.build_pages(46, 2468, 46)
        self.assertEqual([p[:8].hex() for p in pages], [
            "0700000406400004", "0701000406000301", "0702000204000000",
            "0703020406080400", "0704000909000200"])
        for page in pages:
            self.assertEqual(len(page), a.REPORT_LEN)
            self.assertEqual(page[8:], bytes(a.REPORT_LEN - 8))

    def test_out_of_range_values_still_give_valid_digits_and_gauges(self):
        for u, m, t in [(0, 0, 0), (-5, -5, -5), (100, 9999, 99), (250, 70000, 300)]:
            pages = a.build_pages(u, m, t)
            digits = pages[0][3:5] + pages[1][3:5] + pages[3][2:6]
            self.assertTrue(all(d <= 9 for d in digits), (u, m, t))
            self.assertLessEqual(pages[0][7], 12)
            self.assertLessEqual(pages[1][6], 6)
            self.assertLessEqual(pages[3][6], 9)
            self.assertIn(pages[4][6], (1, 2, 3, 4))
        self.assertEqual(pages[0][3:5] + pages[1][3:5] + pages[3][2:6], b"\x09" * 8)


class GaugeRangeTest(unittest.TestCase):
    def read(self, **env):
        names = ["AW5D_TEMP_MIN", "AW5D_TEMP_MAX"]
        saved = {n: os.environ.pop(n, None) for n in names}
        os.environ.update(env)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return a._env_range("TEMP", a.TEMP_RANGE), out.getvalue()
        finally:
            for n in names:
                os.environ.pop(n, None)
                if saved[n] is not None:
                    os.environ[n] = saved[n]

    def test_defaults_and_either_end_alone(self):
        self.assertEqual(self.read(), ((20.0, 100.0), ""))
        self.assertEqual(self.read(AW5D_TEMP_MIN=""), ((20.0, 100.0), ""))
        self.assertEqual(self.read(AW5D_TEMP_MAX="90"), ((20.0, 90.0), ""))
        self.assertEqual(self.read(AW5D_TEMP_MIN="30.5"), ((30.5, 100.0), ""))

    def test_unusable_values_warn_and_use_the_default(self):
        for env in ({"AW5D_TEMP_MAX": "hot"}, {"AW5D_TEMP_MAX": "nan"}, {"AW5D_TEMP_MIN": "-inf"},
                    {"AW5D_TEMP_MIN": "100"}, {"AW5D_TEMP_MIN": "80", "AW5D_TEMP_MAX": "40"}):
            value, out = self.read(**env)
            self.assertEqual(value, a.TEMP_RANGE, env)
            self.assertIn("WARNING", out, env)

    def test_ranges_move_the_gauges_but_not_the_numbers(self):
        normal = a.build_frames(a.PAGED_REPORT, 50, 5000, 90)
        custom = a.build_frames(a.PAGED_REPORT, 50, 5000, 90, (20, 90), (800, 5000))
        self.assertEqual((normal[0][7], normal[3][6]), (10, 8))
        self.assertEqual((custom[0][7], custom[3][6]), (12, 9))
        self.assertEqual(custom[0][:7], normal[0][:7])
        self.assertEqual(custom[3][:6], normal[3][:6])
        low = a.build_frames(a.PAGED_REPORT, 50, 500, 10, (20, 90), (800, 5000))
        self.assertEqual((low[0][7], low[3][6]), (0, 0))

    def test_0407_frame_is_unaffected(self):
        self.assertEqual(a.build_frames(a.STATUS_REPORT, 50, 5000, 90, (20, 90), (800, 5000)),
                         [a.build_packet(50, 5000, 90)])


class SendFramesTest(unittest.TestCase):
    def test_pages_go_out_in_order_as_feature_reports(self):
        calls = []
        real = a.fcntl.ioctl, a.time.sleep
        a.fcntl.ioctl = lambda fd, request, data: calls.append((fd, request, data))
        a.time.sleep = lambda s: calls.append(s)
        try:
            pages = a.build_pages(46, 2468, 46)
            a.send_frames(5, a.PAGED_REPORT, pages)
        finally:
            a.fcntl.ioctl, a.time.sleep = real
        # 0xC0404806 is HIDIOCSFEATURE(64) in the kernel headers.
        self.assertEqual([c for c in calls if isinstance(c, tuple)],
                         [(5, 0xC0404806, page) for page in pages])
        self.assertEqual(calls[1::2], [a.PAGE_GAP] * 4)

    def test_status_report_is_a_single_write(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        frames = a.build_frames(a.STATUS_REPORT, 8, 3753, 59)
        a.send_frames(w, a.STATUS_REPORT, frames)
        self.assertEqual(os.read(r, 4096), a.build_packet(8, 3753, 59))


class CpuUsageTest(unittest.TestCase):
    def test_half_busy(self):
        # dtotal=100, didle=50 -> 50%
        self.assertAlmostEqual(a.cpu_usage_pct((100, 100), (200, 150)), 50.0)

    def test_zero_delta_is_zero(self):
        self.assertEqual(a.cpu_usage_pct((100, 50), (100, 50)), 0.0)

    def test_fully_busy(self):
        # dtotal=100, didle=0 -> 100%
        self.assertAlmostEqual(a.cpu_usage_pct((0, 0), (100, 0)), 100.0)

    def test_result_is_clamped_0_100(self):
        self.assertEqual(a.cpu_usage_pct((100, 0), (50, 0)), 0.0)  # negative dtotal


class EnvIntervalTest(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("AW5D_INTERVAL")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("AW5D_INTERVAL", None)
        else:
            os.environ["AW5D_INTERVAL"] = self._saved

    def test_default_when_unset(self):
        os.environ.pop("AW5D_INTERVAL", None)
        self.assertEqual(a._env_interval(), a.DEFAULT_INTERVAL)

    def test_reads_env_value(self):
        os.environ["AW5D_INTERVAL"] = "3"
        self.assertEqual(a._env_interval(), 3.0)

    def test_invalid_falls_back_to_default(self):
        os.environ["AW5D_INTERVAL"] = "not-a-number"
        self.assertEqual(a._env_interval(), a.DEFAULT_INTERVAL)


class ParseArgsTest(unittest.TestCase):
    def test_default_command_is_run(self):
        self.assertEqual(a.parse_args([]).command, "run")

    def test_all_commands_recognized(self):
        for cmd in ("run", "doctor", "list", "self-update"):
            self.assertEqual(a.parse_args([cmd]).command, cmd)


class RunOnceTest(unittest.TestCase):
    """`--once` must always terminate (regression: it used to hang forever with no device)."""

    def setUp(self):
        import signal
        self._sig = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        self._orig = {n: getattr(a, n) for n in
                      ("find_hidraw", "find_cpu_temp_input", "read_cpu_times", "read_avg_mhz")}
        # Deterministic sensors so the tests don't depend on the host.
        a.find_cpu_temp_input = lambda: None
        a.read_cpu_times = lambda: (1000, 500)
        a.read_avg_mhz = lambda: 3000

    def tearDown(self):
        import signal
        for name, fn in self._orig.items():
            setattr(a, name, fn)
        signal.signal(signal.SIGINT, self._sig[0])
        signal.signal(signal.SIGTERM, self._sig[1])

    def test_once_returns_failure_when_no_device(self):
        a.find_hidraw = lambda *_a, **_k: None  # cooler unplugged
        rc = a.run(a.parse_args(["run", "--once", "--interval", "0.05"]))
        self.assertEqual(rc, 1)  # returns (does NOT hang) with a failure code

    def test_once_dry_run_returns_zero(self):
        rc = a.run(a.parse_args(["run", "--once", "--dry-run", "--interval", "0.05"]))
        self.assertEqual(rc, 0)  # one frame "sent" in dry-run, then exits cleanly


class FakeKernelTest(unittest.TestCase):
    """Base class: point the driver at a fake /sys + /proc tree."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self._saved = (a.SYSFS, a.PROCFS, a._freq_paths, a._open_fds)
        a.SYSFS, a.PROCFS = self.root + "/sys", self.root + "/proc"
        a._freq_paths, a._open_fds = [], {}

    def tearDown(self):
        for fd in a._open_fds.values():
            os.close(fd)
        a.SYSFS, a.PROCFS, a._freq_paths, a._open_fds = self._saved

    def put(self, path, content):
        """Write a file in place (same inode), as the kernel does for live values."""
        path = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content if isinstance(content, bytes) else content.encode())
        return path

    def put_hidraw(self, n, ids, name=b"thing"):
        self.put(f"sys/class/hidraw/hidraw{n}/device/uevent",
                 b"DRIVER=hid-generic\nHID_ID=" + ids.encode() + b"\nHID_NAME=" + name + b"\n")


# Report descriptors read from a real 3402:0406 (interface 0: keyboard, 1: display).
DESC_0406_KEYBOARD = bytes.fromhex("""
    05 01 09 06 a1 01 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02 95 01 75 08 81 01 95 05 75 01
    05 08 19 01 29 05 91 02 95 01 75 03 91 01 95 06 75 08 15 00 26 ff 00 05 07 19 00 2a ff 00 81 00
    c0""")
DESC_0406_DISPLAY = bytes.fromhex("""
    05 0c 09 01 a1 01 85 01 19 00 2a 80 03 15 00 26 80 03 95 01 75 10 81 00 c0 05 01 09 80 a1 01 85
    02 19 81 29 83 15 00 25 01 75 01 95 03 81 02 95 05 81 01 c0 06 00 ff 09 01 a1 01 85 03 1a f1 00
    2a f8 00 15 00 25 01 75 01 95 08 81 02 c0 05 01 09 06 a1 01 85 04 05 07 19 e0 29 e7 15 00 25 01
    75 01 95 08 81 00 95 30 75 01 15 00 25 01 05 07 19 00 29 ff 81 02 c0 05 01 09 06 a1 01 85 05 95
    38 75 01 15 00 25 01 05 07 19 30 29 67 81 02 c0 05 01 09 06 a1 01 85 06 95 38 75 01 15 00 25 01
    05 07 19 68 29 9f 81 02 c0 06 01 ff 09 01 a1 01 85 07 09 03 15 00 26 ff 00 75 08 95 3f b1 02 09
    04 15 00 26 ff 00 75 08 95 3f 91 02 c0""")
DESC_REPORT_10 = bytes.fromhex("06 00 ff 09 01 a1 01 85 10 09 01 75 08 95 3f 91 02 c0")


class DescriptorTest(unittest.TestCase):
    def test_real_0406_descriptors(self):
        self.assertEqual(a._writable_reports(DESC_0406_KEYBOARD), {("output", 0x08, 0)})
        self.assertEqual(a._writable_reports(DESC_0406_DISPLAY),
                         {("feature", 0xFF01, 7), ("output", 0xFF01, 7)})

    def test_truncated_or_odd_descriptors_terminate(self):
        for data in (b"", b"\xfe", b"\xfe\x02\x00\x01\x02\x91\x02", DESC_0406_DISPLAY[:-9], b"\x06"):
            a._writable_reports(data)


class DiscoveryTest(FakeKernelTest):
    COOLER = "0003:00003402:00000407"

    def test_finds_the_cooler_among_other_devices(self):
        self.put_hidraw(0, "0003:0000046D:0000C52B")
        self.put_hidraw(3, self.COOLER)
        self.assertEqual(a.find_hidraw(), "/dev/hidraw3")

    def test_0406_picks_the_display_not_the_keyboard(self):
        for n, desc in ((13, DESC_0406_KEYBOARD), (14, DESC_0406_DISPLAY)):
            self.put_hidraw(n, "0003:00003402:00000406")
            self.put(f"sys/class/hidraw/hidraw{n}/device/report_descriptor", desc)
        self.assertEqual(a.find_hidraw(), "/dev/hidraw14")

    def test_same_vendor_but_unsupported_product_is_not_auto_selected(self):
        self.put_hidraw(0, "0003:00003402:00000405")
        self.assertIsNone(a.find_hidraw())

    def test_udev_rule_covers_every_supported_product(self):
        with open(os.path.join(ROOT, "udev", "99-aw5d-lcd.rules")) as fh:
            rules = [line for line in fh if line.startswith("SUBSYSTEM")]
        ids = re.findall(r'(?:idProduct}=="|0003:3402:)([0-9A-F]{4})', "".join(rules))
        self.assertEqual({int(x, 16) for x in ids}, set(a.PRODUCT_IDS))

    def test_none_when_absent(self):
        self.put_hidraw(0, "0003:0000046D:0000C52B")
        self.assertIsNone(a.find_hidraw())

    def test_undecodable_name_on_another_device_is_harmless(self):
        self.put_hidraw(0, "0003:0000046D:0000C52B", name=b"caf\xe9 \xff keyboard")
        self.put_hidraw(1, self.COOLER)
        self.assertEqual(a.find_hidraw(), "/dev/hidraw1")


class SensorTest(FakeKernelTest):
    def test_temperature_prefers_cpu_chip_and_package_label(self):
        self.put("sys/class/hwmon/hwmon0/name", "amdgpu\n")
        self.put("sys/class/hwmon/hwmon0/temp1_input", "90000\n")
        self.put("sys/class/hwmon/hwmon1/name", "k10temp\n")
        self.put("sys/class/hwmon/hwmon1/temp1_label", "Tctl\n")
        self.put("sys/class/hwmon/hwmon1/temp1_input", "59125\n")
        path = a.find_cpu_temp_input()
        self.assertTrue(path.endswith("hwmon1/temp1_input"))
        self.assertEqual(a.read_temp_c(path), 59.125)

    def test_live_reads_see_new_values_without_reopening(self):
        path = self.put("temp", "59125\n")
        self.assertEqual(a.read_temp_c(path), 59.125)
        fds = dict(a._open_fds)
        self.put("temp", "7000\n")  # shorter: no stale tail may leak through
        self.assertEqual(a.read_temp_c(path), 7.0)
        self.assertEqual(a._open_fds, fds)

    def test_live_read_of_the_real_proc_stat_advances(self):
        a.PROCFS = "/proc"
        first = a.read_cpu_times()
        deadline = time.monotonic() + 5
        while a.read_cpu_times() == first and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertGreater(a.read_cpu_times()[0], first[0])

    def test_guest_time_is_not_counted_twice(self):
        #                    user nice sys idle iow irq sirq steal guest gnice
        self.put("proc/stat", "cpu  500 0 0 500 0 0 0 0 500 0\ncpu0 1 2 3\n")
        self.assertEqual(a.cpu_usage_pct((0, 0), a.read_cpu_times()), 50.0)

    def test_mhz_averages_and_ignores_an_unreadable_core(self):
        for n, khz in enumerate(["3000000\n", "4000000\n", "<unknown>\n"]):
            self.put(f"sys/devices/system/cpu/cpu{n}/cpufreq/scaling_cur_freq", khz)
        self.assertEqual(a.read_avg_mhz(), 3500)

    def test_mhz_falls_back_to_cpuinfo(self):
        self.put("proc/cpuinfo", "processor : 0\ncpu MHz\t\t: 3000.5\n\ncpu MHz\t\t: 4000.5\n")
        self.assertEqual(a.read_avg_mhz(), 3500)

    def test_mhz_is_zero_when_unknown(self):
        self.assertEqual(a.read_avg_mhz(), 0)


class OpenDeviceTest(FakeKernelTest):
    """Uses /dev/null as the character device; the fake tree decides what it 'is'."""

    def identify(self, ids, descriptor=b""):
        st = os.stat("/dev/null")
        hid_dir = f"sys/dev/char/{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}/device"
        self.put(hid_dir + "/uevent", f"HID_ID={ids}\n")
        self.put(hid_dir + "/report_descriptor", descriptor)

    def test_refuses_an_ordinary_file_and_leaves_it_alone(self):
        path = self.put("notes.txt", "precious")
        with self.assertRaises(OSError):
            a.open_device(path)
        with open(path) as fh:
            self.assertEqual(fh.read(), "precious")

    def test_refuses_a_non_hid_character_device(self):
        with self.assertRaises(OSError):
            a.open_device("/dev/null")

    def test_refuses_another_vendors_hid_device(self):
        self.identify("0003:0000046D:0000C52B")
        with self.assertRaises(OSError):
            a.open_device("/dev/null")

    def test_refuses_an_interface_without_a_known_report(self):
        for desc in (DESC_0406_KEYBOARD, b""):
            self.identify("0003:00003402:00000406", desc)
            with self.assertRaisesRegex(OSError, "accepts no display report"):
                a.open_device("/dev/null")

    def test_protocol_follows_what_the_device_declares(self):
        for pid, desc, protocol in (("0407", b"", a.STATUS_REPORT),
                                    ("0406", DESC_0406_DISPLAY, a.PAGED_REPORT),
                                    ("0405", DESC_REPORT_10, a.STATUS_REPORT)):
            self.identify(f"0003:00003402:0000{pid}", desc)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                fd, chosen = a.open_device("/dev/null")
            os.close(fd)
            self.assertEqual(chosen, protocol)
            self.assertEqual("untested variant" in out.getvalue(), pid == "0405")


class IntervalTest(unittest.TestCase):
    def check(self, value):
        with contextlib.redirect_stdout(io.StringIO()):
            return a._checked_interval(value)

    def test_unusable_values_are_replaced(self):
        self.assertEqual(self.check(float("nan")), a.DEFAULT_INTERVAL)
        self.assertEqual(self.check(float("inf")), a.MAX_INTERVAL)
        self.assertEqual(self.check(0), a.MIN_INTERVAL)
        self.assertEqual(self.check(-3), a.MIN_INTERVAL)

    def test_usable_values_are_kept(self):
        for value in (0.1, 1.0, 5.0):
            self.assertEqual(self.check(value), value)


class RunLoopTest(FakeKernelTest):
    """Drive run() through a scripted series of sleeps, one per loop iteration."""

    def run_loop(self, steps, argv=("run", "--dry-run")):
        import signal
        signals = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        steps = iter(steps)

        def fake_sleep(_seconds):
            step = next(steps, None)
            if step is None:
                raise a.Stop()
            step()

        real_sleep, a.time.sleep = a.time.sleep, fake_sleep
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(a.run(a.parse_args(list(argv))), 0)
        finally:
            a.time.sleep = real_sleep
            for sig, handler in signals.items():
                signal.signal(sig, handler)
        return out.getvalue()

    def add_sensor(self, n, value):
        self.put(f"sys/class/hwmon/hwmon{n}/name", "k10temp\n")
        self.put(f"sys/class/hwmon/hwmon{n}/temp1_input", f"{value}\n")

    def test_sensor_that_appears_after_start_is_picked_up(self):
        self.put("proc/stat", "cpu 1 0 0 1\n")
        self.addCleanup(setattr, a, "SENSOR_RETRY", a.SENSOR_RETRY)
        a.SENSOR_RETRY = 0.0
        out = self.run_loop([lambda: None, lambda: self.add_sensor(2, 61000)])
        self.assertIn("temp=  0.0C", out)
        self.assertIn("temp= 61.0C", out)

    def test_renumbered_sensor_is_found_again(self):
        self.put("proc/stat", "cpu 1 0 0 1\n")
        self.add_sensor(1, 50000)

        def renumber():
            # What the kernel does when the driver reloads: reads of the held-open file start
            # failing (here: its fd now refers to a directory), and the chip comes back
            # under a new number.
            old = self.root + "/sys/class/hwmon/hwmon1/temp1_input"
            dirfd = os.open(self.root, os.O_RDONLY)
            os.dup2(dirfd, a._open_fds[old])
            os.close(dirfd)
            shutil.rmtree(self.root + "/sys/class/hwmon/hwmon1")
            self.add_sensor(4, 52000)

        out = self.run_loop([lambda: None, renumber, lambda: None])
        self.assertIn("temp= 50.0C", out)
        self.assertIn("sensor read failed", out)
        self.assertIn("temp= 52.0C", out)

    def test_missing_cooler_is_logged_once(self):
        self.put("proc/stat", "cpu 1 0 0 1\n")
        out = self.run_loop([lambda: None] * 6, argv=("run",))
        self.assertEqual(out.count("not found; will keep looking"), 1)

    def test_stop_during_startup_is_clean(self):
        self.put("proc/stat", "cpu 1 0 0 1\n")
        self.assertIn("stopping", self.run_loop([]))


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class UpdateSafetyTest(unittest.TestCase):
    """Neither updater may destroy files that were already in AW5D_SRC_DIR."""

    COMMANDS = ([sys.executable, os.path.join(ROOT, "aw5d_lcd.py"), "self-update"],
                ["bash", os.path.join(ROOT, "bootstrap.sh")])

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.file = os.path.join(self.dir, "thesis.txt")
        with open(self.file, "w") as fh:
            fh.write("precious")

    def git(self, *args):
        subprocess.run(["git", "-C", self.dir, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def assert_refused(self, message):
        env = dict(os.environ, AW5D_SRC_DIR=self.dir)
        for cmd in self.COMMANDS:
            res = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertNotEqual(res.returncode, 0, cmd)
            self.assertIn(message, res.stderr)
            with open(self.file) as fh:
                self.assertEqual(fh.read(), "precious")

    def test_directory_that_is_not_a_checkout(self):
        self.assert_refused(b"already exists and is not an empty directory")

    def test_checkout_with_local_work(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assert_refused(b"has local changes or commits")  # untracked file
        self.git("add", ".")
        self.git("commit", "-q", "-m", "local work")
        self.assert_refused(b"has local changes or commits")  # unpushed commit


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class UpdateChannelTest(unittest.TestCase):
    """Both updaters against a local stand-in for the GitHub repo."""

    COMMANDS = UpdateSafetyTest.COMMANDS

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.remote = os.path.join(self.tmp, "remote")
        self.git(self.tmp, "init", "-q", self.remote)
        self.git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        for tag in ("v1.9.0", "v1.10.0", "v2.0.0-rc1"):
            self.commit(tag)
            self.git(self.remote, "tag", tag)
        self.commit("main")
        fake_bin = os.path.join(self.tmp, "bin")
        os.mkdir(fake_bin)
        with open(os.path.join(fake_bin, "systemctl"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(fh.name, 0o755)
        self.env = dict(os.environ, HOME=self.tmp, GIT_CONFIG_COUNT="1",
                        GIT_CONFIG_KEY_0=f"url.file://{self.remote}.insteadOf",
                        GIT_CONFIG_VALUE_0=a.REPO_URL,
                        PATH=fake_bin + os.pathsep + os.environ["PATH"])
        self.env.pop("AW5D_CHANNEL", None)

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def commit(self, version):
        with open(os.path.join(self.remote, "install.sh"), "w") as fh:
            fh.write(f'echo {version} > "$AW5D_SRC_DIR.installed"\n')
        self.git(self.remote, "add", ".")
        self.git(self.remote, "commit", "-q", "-m", version)

    def update(self, cmd, src, channel=None):
        env = dict(self.env, AW5D_SRC_DIR=src)
        if channel:
            env["AW5D_CHANNEL"] = channel
        res = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(res.returncode, 0, res.stdout.decode())
        with open(src + ".installed") as fh:
            return fh.read().strip()

    def test_release_by_default_and_switching_channels(self):
        for n, cmd in enumerate(self.COMMANDS):
            src = os.path.join(self.tmp, f"src{n}")
            self.assertEqual(self.update(cmd, src), "v1.10.0")          # fresh; not 1.9 or the rc
            self.assertEqual(self.update(cmd, src), "v1.10.0")          # already there
            self.assertEqual(self.update(cmd, src, "main"), "main")
            self.assertEqual(self.update(cmd, src), "v1.10.0")          # and back

    def test_checkout_made_by_an_older_version_moves_to_the_release(self):
        for n, cmd in enumerate(self.COMMANDS):
            src = os.path.join(self.tmp, f"old{n}")
            subprocess.run(["git", "clone", "--depth", "1", "-q", a.REPO_URL, src],
                           env=self.env, check=True)
            self.assertEqual(self.update(cmd, src), "v1.10.0")

    def test_new_release_is_picked_up(self):
        srcs = [os.path.join(self.tmp, f"new{n}") for n in range(len(self.COMMANDS))]
        for cmd, src in zip(self.COMMANDS, srcs):
            self.update(cmd, src)
        self.commit("v1.11.0")
        self.git(self.remote, "tag", "v1.11.0")
        for cmd, src in zip(self.COMMANDS, srcs):
            self.assertEqual(self.update(cmd, src), "v1.11.0")

    def test_unknown_channel_is_refused(self):
        for cmd in self.COMMANDS:
            env = dict(self.env, AW5D_SRC_DIR=os.path.join(self.tmp, "x"), AW5D_CHANNEL="beta")
            res = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(b"beta", res.stdout)


if __name__ == "__main__":
    unittest.main()
