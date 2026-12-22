# Contributing

Thanks for helping make the iBUYPOWER AW5 / AW5D usable on Linux!

## Reporting a new cooler variant

PIDs `0x0407` ("CoolerMaster") and `0x0406` ("Levelplay") are supported. If you have a
`0x0405` or any other AW5-family unit, please open a
**New device variant** issue with:

- your `lsusb` line (the `xxxx:xxxx` ID),
- whether `python3 aw5d_lcd.py --list` detects it,
- whether the gauge lights up with the correct temperature when you run it.

Variants can differ: the `0x0406` has no `report 0x10` at all. `RESEARCH.md` shows how to read
a device's report descriptor, which is the quickest way to tell.

## Dev notes

- The driver is a **single, dependency-free file** (`aw5d_lcd.py`, Python 3 standard
  library only). Please keep it that way — no `pip` requirements.
- Protocol details and how it was reverse-engineered live in
  [`RESEARCH.md`](RESEARCH.md).
- Test without a device: `python3 aw5d_lcd.py --dry-run --verbose`.
- Unit tests (stdlib `unittest`, no pip needed): `python3 -m unittest discover -s tests`
  (or `just test`).
- If you change the packet format (`build_packet`), add/adjust a case in
  `tests/test_aw5d_lcd.py` — the idle frame is asserted **byte-for-byte** against the
  captured golden packet.
- Before opening a PR, run the tests + `python3 -m py_compile aw5d_lcd.py` (and
  `ruff check` if you have it). CI runs all of these on every PR.

## Clean-room rule (please read)

This project ships **no vendor code** — no decompiled sources, firmware, or
bundled binaries. Everything here comes from our own *observation* of how the
hardware behaves, for **interoperability** (the same posture as the sibling
deepcool / thermalright / lian-li Linux projects). Please don't paste vendor
source or firmware into issues or PRs.

## Scope

The stock firmware gauge is implemented. The custom-image / GIF "ScreenTime"
mode is out of scope for now, but a clean-room PR for it is welcome.
