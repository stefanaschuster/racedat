"""Tests für den RBX-Parser (RaceBox Mini S / Micro, racetools/racebox/rbx.py).

Synthetische Fahrt auf einem Oval mit bekannter Schräglage: Geraden, Kurven mit
Übergangsbögen, 25 Hz. Der Gyro sitzt auf einer "falschen" Achse mit Drift und
Rauschen, damit die automatische Achsen-/Vorzeichenwahl geprüft wird.

Run: python3 -m pytest tests/test_rbx_parser.py -v
oder: python3 tests/test_rbx_parser.py
"""
import json
import math
import os
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from parsers import parse_rbx
from parsers.rbx_parser import is_rbx, read_rbx
from parsers.channel_roles import ROLES, build_available_extras, suggest_channel
from laps import detect_laps, extract_lap_data

G = 9.80665
V = 25.0            # m/s = 90 km/h
R = 60.0            # Kurvenradius m
STRAIGHT = 400.0
CLOTHOID = 30.0     # Übergangsbogen m
RATE = 25
LEAN_TRUE = math.degrees(math.atan(V * V / (R * G)))   # 46.7°
# je Kurve: Übergang + Bogen (πR − L) + Übergang = 180°, Länge πR + L
LAP_LEN = 2 * STRAIGHT + 2 * (math.pi * R + CLOTHOID)


def _frame(mid, payload):
    body = bytes((0xFF, mid)) + struct.pack("<H", len(payload)) + payload
    a = b = 0
    for x in body:
        a = (a + x) & 0xFF
        b = (b + a) & 0xFF
    return b"\xb5\x62" + body + bytes((a, b))


def _curvature(s, lap_len):
    """Krümmung entlang der Strecke: Gerade, Übergang, Bogen, Übergang, ..."""
    arc = math.pi * R - CLOTHOID   # Bogenlänge mit voller Krümmung je Kurve
    seg = [STRAIGHT, CLOTHOID, arc, CLOTHOID] * 2
    s = s % lap_len
    for i, L in enumerate(seg):
        if s < L:
            k = i % 4
            if k == 0:
                return 0.0
            if k == 1:
                return (s / L) / R
            if k == 2:
                return 1.0 / R
            return (1 - s / L) / R
        s -= L
    return 0.0


def make_rbx(path, laps=5, direction=1, gyro_axis="x", gyro_sign=-1.0,
             gyro_bias=1.5, seed=1, rate=RATE, fix_from=0, pause_at=None):
    """Schreibt eine .rbx mit `laps` Runden. direction=1: Rechtskurven."""
    rng = np.random.default_rng(seed)
    lap_len = LAP_LEN
    n = int(laps * lap_len / V * rate)
    dt = 1.0 / rate
    t0 = datetime(2026, 9, 12, 9, 30, tzinfo=timezone.utc).timestamp()
    x = y = 0.0
    psi = 0.0
    lean_prev = 0.0
    frames = [_frame(0x26, struct.pack("<BBBBHHHH", 1, 0, {25: 0, 10: 1}[rate], 0x1F, 1389, 30, 30, 300))]
    truth = []
    itow0 = 120_000_000
    for i in range(n):
        s = i * dt * V
        kappa = direction * _curvature(s, lap_len)
        lean = math.degrees(math.atan(V * V * kappa / G))
        roll = (lean - lean_prev) / dt if i else 0.0
        lean_prev = lean
        psi += V * kappa * dt
        x += V * math.sin(psi) * dt      # Ost
        y += V * math.cos(psi) * dt      # Nord
        lat = 48.0 + y / 111_320.0
        lon = 9.0 + x / (111_320.0 * math.cos(math.radians(48.0)))
        ts = t0 + i * dt
        if pause_at is not None and i >= pause_at:
            ts += 60  # Pause 60 s
        dtm = datetime.fromtimestamp(ts, timezone.utc)
        heading = (math.degrees(psi) + rng.normal(0, 0.3)) % 360
        gyro = {"x": 0.0, "y": 0.0}
        gyro[gyro_axis] = gyro_sign * roll + gyro_bias + rng.normal(0, 0.8)
        fix_ok = i >= fix_from
        itow = itow0 + int(round((ts - t0) * 1000))
        rec = struct.pack(
            "<IHBBBBBBIiBBBBiiiiIIiiIIHBB6h", itow, dtm.year, dtm.month, dtm.day, dtm.hour,
            dtm.minute, dtm.second, 0x07, 25, int((ts % 1) * 1e9),
            3 if fix_ok else 0, 0x21 if fix_ok else 0, 0xE0, 15,
            int(round(lon * 1e7)), int(round(lat * 1e7)), 300_000, 280_000, 800, 1500,
            int(V * 1000 + rng.normal(0, 30)), int(heading * 1e5), 150, 50_000, 120, 0 if fix_ok else 1, 85,
            int(math.sin(math.radians(lean)) * 0), 10, 1000,
            int(round(gyro["x"] * 100)), int(round(gyro["y"] * 100)), int(rng.normal(0, 50)))
        frames.append(_frame(0x21, rec))
        truth.append(lean)
        if pause_at is not None and i == pause_at - 1:
            frames.append(_frame(0x26, struct.pack("<BBBBHHHH", 2, 0, 0, 0x1F, 1389, 30, 30, 300)))
    frames.append(_frame(0x26, struct.pack("<BBBBHHHH", 0, 0, 0, 0x1F, 1389, 30, 30, 300)))
    meta = {"format": "rbx", "version": 1, "tool": "test", "rate_hz": rate,
            "device": {"model": "RaceBox Mini S", "serial": "1234567890", "firmware": "3.3"},
            "start_utc": "2026-09-12T09:30:00.000Z"}
    with open(path, "wb") as f:
        f.write(b"RBX1\n" + json.dumps(meta).encode() + b"\n" + b"".join(frames))
    return np.array(truth)


def _tmp():
    return tempfile.mktemp(suffix=".rbx")


class TestRead(unittest.TestCase):
    def test_magic_and_sniff(self):
        p = _tmp()
        make_rbx(p, laps=1)
        try:
            self.assertTrue(is_rbx(p))
            meta, raw, bad = read_rbx(p)
            self.assertEqual(bad, 0)
            self.assertEqual(len(raw) % 80, 0)
            self.assertEqual(meta["device"]["serial"], "1234567890")
        finally:
            os.remove(p)

    def test_not_rbx(self):
        p = _tmp()
        Path(p).write_bytes(b"Time,Latitude\n")
        try:
            self.assertFalse(is_rbx(p))
            with self.assertRaises(ValueError):
                parse_rbx(p)
        finally:
            os.remove(p)

    def test_corrupt_frame_skipped(self):
        p = _tmp()
        make_rbx(p, laps=1)
        data = bytearray(Path(p).read_bytes())
        nl = data.index(b"\n", 5) + 1
        data[nl + 20 + 30] ^= 0xFF          # Datensatz 1 kaputt (nach Start-Marker, 20 Byte)
        Path(p).write_bytes(bytes(data))
        try:
            meta, raw, bad = read_rbx(p)
            self.assertGreaterEqual(bad, 1)
            tr = parse_rbx(p)
            self.assertGreater(len(tr["time"]), 1000)
        finally:
            os.remove(p)


class TestParse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = _tmp()
        cls.truth = make_rbx(cls.path, laps=5)
        cls.tr = parse_rbx(cls.path)

    @classmethod
    def tearDownClass(cls):
        os.remove(cls.path)

    def test_contract(self):
        tr = self.tr
        for k in ("meta", "time", "lat", "lon", "speed", "finish_line", "source_format"):
            self.assertIn(k, tr)
        self.assertEqual(tr["source_format"], "RACEBOX_RBX")
        n = len(tr["time"])
        for k in ("lat", "lon", "speed", "altitude", "gforce_x", "gyro_x"):
            self.assertEqual(len(tr[k]), n, k)
        self.assertTrue(np.all(np.diff(tr["time"]) > 0))
        self.assertAlmostEqual(float(np.median(np.diff(tr["time"]))), 0.04, places=3)

    def test_units(self):
        self.assertAlmostEqual(float(np.median(self.tr["speed"])), 90.0, delta=0.5)
        self.assertAlmostEqual(float(self.tr["lat"][0]), 48.0, delta=0.001)
        self.assertAlmostEqual(float(np.median(self.tr["altitude"])), 280.0, places=1)
        self.assertAlmostEqual(float(np.median(self.tr["gforce_z"])), 1.0, places=2)

    def test_meta(self):
        m = self.tr["meta"]
        self.assertEqual(m["DATE"], "2026-09-12")
        self.assertEqual(m["LOGGER"], "RaceBox Mini S 1234567890")
        self.assertEqual(m["SAMPLE_RATE_HZ"], 25)

    def test_lean_axis_detected(self):
        info = self.tr["lean_info"]
        self.assertEqual(info["method"], "gps+gyro")
        self.assertEqual(info["axis"], "-x")
        self.assertGreater(abs(info["corr"]), 0.8)

    def _lean(self):
        return self.tr["channels"]["Lean_Angle"]["data"]

    def test_lean_steady_corner(self):
        lean, truth = self._lean(), self.truth
        steady = truth > LEAN_TRUE - 0.1
        err = np.abs(lean[steady] - truth[steady])
        self.assertLess(float(np.median(err)), 1.0)
        self.assertLess(float(np.percentile(err, 95)), 2.5)

    def test_lean_straight(self):
        lean, truth = self._lean(), self.truth
        straight = np.abs(truth) < 0.01
        self.assertLess(float(np.percentile(np.abs(lean[straight]), 95)), 2.5)

    def test_lean_transitions(self):
        lean, truth = self._lean(), self.truth
        trans = (np.abs(truth) > 5) & (np.abs(truth) < LEAN_TRUE - 1)
        self.assertLess(float(np.median(np.abs(lean[trans] - truth[trans]))), 3.0)

    def test_laps_and_lean_channel_per_lap(self):
        laps = detect_laps(self.tr)
        full = [l for l in laps if abs(l["duration"] - LAP_LEN / V) < 1.0]
        self.assertGreaterEqual(len(full), 3)
        ld = extract_lap_data(self.tr, full[0])
        self.assertIn("ch_Lean_Angle", ld["extra_channels"])
        ch = ld["extra_channels"]["ch_Lean_Angle"]
        self.assertEqual(ch["unit"], "°")
        self.assertAlmostEqual(float(np.max(ch["data"])), LEAN_TRUE, delta=2.5)
        self.assertIn("gforce_x", ld["extra_channels"])

    def test_lean_role_suggested(self):
        laps = detect_laps(self.tr)
        ld = extract_lap_data(self.tr, laps[1])
        avail = build_available_extras(self.tr, ld)
        lean_role = next(r for r in ROLES if r["id"] == "lean")
        self.assertEqual(suggest_channel(lean_role, avail), "ch_Lean_Angle")


class TestVariants(unittest.TestCase):
    def test_left_turns_negative(self):
        p = _tmp()
        truth = make_rbx(p, laps=3, direction=-1)
        try:
            lean = parse_rbx(p)["channels"]["Lean_Angle"]["data"]
            steady = truth < -LEAN_TRUE + 0.1
            self.assertAlmostEqual(float(np.median(lean[steady])), -LEAN_TRUE, delta=1.5)
        finally:
            os.remove(p)

    def test_gyro_on_y_positive(self):
        p = _tmp()
        make_rbx(p, laps=3, gyro_axis="y", gyro_sign=1.0)
        try:
            info = parse_rbx(p)["lean_info"]
            self.assertEqual(info["axis"], "+y")
        finally:
            os.remove(p)

    def test_gyro_useless_falls_back_to_gps(self):
        p = _tmp()
        truth = make_rbx(p, laps=3, gyro_sign=0.0, gyro_bias=0.0)
        try:
            tr = parse_rbx(p)
            self.assertEqual(tr["lean_info"]["method"], "gps")
            lean = tr["channels"]["Lean_Angle"]["data"]
            steady = truth > LEAN_TRUE - 0.1
            self.assertLess(float(np.median(np.abs(lean[steady] - truth[steady]))), 1.5)
        finally:
            os.remove(p)

    def test_no_fix_records_dropped(self):
        p = _tmp()
        make_rbx(p, laps=1, fix_from=100)
        try:
            tr = parse_rbx(p)
            meta, raw, _ = read_rbx(p)
            self.assertEqual(len(tr["time"]), len(raw) // 80 - 100)
        finally:
            os.remove(p)

    def test_pause_gap(self):
        p = _tmp()
        make_rbx(p, laps=2, pause_at=1500)
        try:
            tr = parse_rbx(p)
            gaps = np.diff(tr["time"])
            self.assertAlmostEqual(float(gaps.max()), 60.04, delta=0.01)
            self.assertTrue(np.all(np.isfinite(tr["channels"]["Lean_Angle"]["data"])))
        finally:
            os.remove(p)

    def test_10hz(self):
        p = _tmp()
        truth = make_rbx(p, laps=3, rate=10)
        try:
            tr = parse_rbx(p)
            self.assertEqual(tr["meta"]["SAMPLE_RATE_HZ"], 10)
            lean = tr["channels"]["Lean_Angle"]["data"]
            steady = truth > LEAN_TRUE - 0.1
            self.assertLess(float(np.median(np.abs(lean[steady] - truth[steady]))), 1.5)
        finally:
            os.remove(p)


class TestDispatch(unittest.TestCase):
    def test_webserver_accepts_rbx(self):
        import webserver
        self.assertIn(".rbx", webserver.ALLOWED_EXTS)
        p = _tmp()
        make_rbx(p, laps=1)
        try:
            self.assertEqual(webserver.parse_track(p)["source_format"], "RACEBOX_RBX")
        finally:
            os.remove(p)

    def test_lap_compare_cli(self):
        import lap_compare
        p = _tmp()
        make_rbx(p, laps=1)
        try:
            self.assertEqual(lap_compare.parse_track(p)["source_format"], "RACEBOX_RBX")
        finally:
            os.remove(p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
