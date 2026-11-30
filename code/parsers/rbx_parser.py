"""Parser für .rbx-Dateien (RaceBox Mini S / Micro, erzeugt von racetools/racebox/rbx.py).

Format (Version 1), siehe racetools/docs/rbx-format.md:
  b"RBX1\\n" + JSON-Metadaten (eine Zeile) + UBX-Rahmen in Originalreihenfolge
  0xFF 0x21  Datensatz, 80 Byte (Aufbau laut RaceBox BLE Protocol Rev. 9)
  0xFF 0x26  Zustandswechsel der Aufnahme (Start/Pause/Stop)

Die Box liefert keine Runden und keine Schräglage. Runden erkennt racedat über
die automatische Ziellinie (wie bei RaceBox-CSV ohne Rundenspalte). Die
Schräglage wird hier berechnet (Kanal "Lean_Angle", Grad, rechts positiv):

  1. Aus GPS: tan(phi) = v * dpsi/dt / g. Geschwindigkeit v mal Gierrate aus dem
     GPS-Kurs ergibt die Querbeschleunigung im Kreis. Unabhängig davon, wie die
     Box montiert ist. Gibt die "physikalische" Schräglage des Schwerpunkts.
     Durch Reifenbreite und Fahrerhaltung kann die echte Schräglage des
     Motorrads ein paar Grad davon abweichen.
  2. Feinschliff mit dem Gyro: Die Rollrate der Box wird in einem
     Komplementärfilter dazugenommen (schnelle Wechsel vom Gyro, Langzeitwert
     vom GPS). Welche Achse und welches Vorzeichen der Rollachse entsprechen,
     wird pro Datei aus den Daten bestimmt (Korrelation mit der GPS-Rollrate).
     Passt keine Achse gut genug (Box schräg montiert), bleibt es bei 1.
"""
from __future__ import annotations

import json
import struct
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import numpy as np

RBX_MAGIC = b"RBX1\n"
G = 9.80665

# 80-Byte-Datensatz, Little Endian (RaceBox BLE Protocol Rev. 9, "RaceBox Data Message")
REC_DTYPE = np.dtype([
    ("itow", "<u4"), ("year", "<u2"), ("month", "u1"), ("day", "u1"),
    ("hour", "u1"), ("minute", "u1"), ("second", "u1"), ("valid", "u1"),
    ("tacc", "<u4"), ("nano", "<i4"), ("fix", "u1"), ("fixflags", "u1"),
    ("dtflags", "u1"), ("sats", "u1"), ("lon", "<i4"), ("lat", "<i4"),
    ("alt_wgs", "<i4"), ("alt_msl", "<i4"), ("hacc", "<u4"), ("vacc", "<u4"),
    ("speed", "<i4"), ("heading", "<i4"), ("sacc", "<u4"), ("headacc", "<u4"),
    ("pdop", "<u2"), ("llflags", "u1"), ("batt", "u1"),
    ("gx", "<i2"), ("gy", "<i2"), ("gz", "<i2"),
    ("rx", "<i2"), ("ry", "<i2"), ("rz", "<i2"),
])
assert REC_DTYPE.itemsize == 80

LEAN_MIN_SPEED_MS = 20 / 3.6     # darunter ist der GPS-Kurs zu unruhig
LEAN_MAX_DEG = 70.0
GAP_S = 0.5                      # größere Zeitlücke = Pause, Filter neu starten
FUSION_TAU_S = 1.0               # Zeitkonstante Komplementärfilter
FUSION_MIN_CORR = 0.6            # Mindest-Korrelation Gyro-Achse <-> GPS-Rollrate


def is_rbx(filepath: str) -> bool:
    with open(filepath, "rb") as f:
        return f.read(len(RBX_MAGIC)) == RBX_MAGIC


def _checksum(body: bytes) -> bytes:
    a = b = 0
    for x in body:
        a = (a + x) & 0xFF
        b = (b + a) & 0xFF
    return bytes((a, b))


def read_rbx(filepath: str) -> Tuple[Dict[str, Any], bytes, int]:
    """Liefert (Metadaten, aneinandergehängte 80-Byte-Datensätze, Anzahl kaputter Rahmen)."""
    data = open(filepath, "rb").read()
    if not data.startswith(RBX_MAGIC):
        raise ValueError("RBX: keine .rbx-Datei (Kennung RBX1 fehlt)")
    nl = data.find(b"\n", len(RBX_MAGIC))
    if nl < 0:
        raise ValueError("RBX: Metadaten-Zeile fehlt")
    meta = json.loads(data[len(RBX_MAGIC):nl].decode("utf-8"))
    if meta.get("version", 1) > 1:
        raise ValueError(f"RBX: Version {meta.get('version')} wird nicht unterstützt")
    recs = bytearray()
    bad = 0
    pos, n = nl + 1, len(data)
    while pos + 8 <= n:
        if data[pos] != 0xB5 or data[pos + 1] != 0x62:
            nxt = data.find(b"\xb5\x62", pos + 1)
            bad += 1
            if nxt < 0:
                break
            pos = nxt
            continue
        length = data[pos + 4] | (data[pos + 5] << 8)
        end = pos + 8 + length
        if end > n:
            bad += 1
            break
        if _checksum(data[pos + 2:end - 2]) != data[end - 2:end]:
            bad += 1
            pos += 2
            continue
        if data[pos + 2] == 0xFF and data[pos + 3] == 0x21 and length == 80:
            recs += data[pos + 6:end - 2]
        pos = end
    return meta, bytes(recs), bad


def _smooth(x: np.ndarray, win: int) -> np.ndarray:
    if win <= 1 or len(x) < win:
        return x.copy()
    k = np.ones(win) / win
    pad = win // 2
    xp = np.concatenate([np.full(pad, x[0]), x, np.full(win - 1 - pad, x[-1])])
    return np.convolve(xp, k, mode="valid")


def _segments(t: np.ndarray):
    """Zusammenhängende Abschnitte ohne Zeitlücke > GAP_S (Pausen)."""
    cuts = np.where(np.diff(t) > GAP_S)[0] + 1
    edges = np.concatenate([[0], cuts, [len(t)]])
    return list(zip(edges[:-1], edges[1:]))


def compute_lean(t: np.ndarray, speed_ms: np.ndarray, heading_deg: np.ndarray,
                 gyro: Dict[str, np.ndarray], rate_hz: float) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Schräglage in Grad (rechts positiv) und Info, wie sie berechnet wurde."""
    n = len(t)
    lean_gps = np.zeros(n)
    win = max(1, int(round(0.4 * rate_hz)))
    segs = _segments(t)
    for s, e in segs:
        if e - s < 3:
            continue
        psi = np.unwrap(np.radians(heading_deg[s:e]))
        yaw = np.gradient(psi, t[s:e])
        v = speed_ms[s:e]
        a_lat = _smooth(v * yaw, win)
        phi = np.degrees(np.arctan(a_lat / G))
        phi[v < LEAN_MIN_SPEED_MS] = 0.0
        lean_gps[s:e] = phi
    lean_gps = np.clip(lean_gps, -LEAN_MAX_DEG, LEAN_MAX_DEG)

    info: Dict[str, Any] = {"method": "gps", "axis": None, "corr": None}
    moving = speed_ms > LEAN_MIN_SPEED_MS
    if n < rate_hz * 20 or moving.sum() < rate_hz * 10:
        return lean_gps, info

    # Rollrate laut GPS, um die passende Gyro-Achse zu finden
    roll_gps = np.zeros(n)
    for s, e in segs:
        if e - s >= 3:
            roll_gps[s:e] = np.gradient(lean_gps[s:e], t[s:e])
    roll_gps = _smooth(roll_gps, win)

    best = (0.0, None, 0.0)
    for axis in ("x", "y"):
        g = gyro[axis]
        straight = moving & (np.abs(lean_gps) < 3)
        bias = float(np.median(g[straight])) if straight.sum() > rate_hz else 0.0
        gs = _smooth(g - bias, win)
        a, b = gs[moving], roll_gps[moving]
        if a.std() < 1e-6 or b.std() < 1e-6:
            continue
        c = float(np.corrcoef(a, b)[0, 1])
        if abs(c) > abs(best[0]):
            best = (c, axis, bias)
    corr, axis, bias = best
    if axis is None or abs(corr) < FUSION_MIN_CORR:
        info["corr"] = round(corr, 3) if axis else None
        return lean_gps, info

    sign = 1.0 if corr > 0 else -1.0
    rate = sign * (gyro[axis] - bias)
    lean = np.zeros(n)
    for s, e in segs:
        phi = lean_gps[s]
        lean[s] = phi
        for k in range(s + 1, e):
            dt = t[k] - t[k - 1]
            alpha = FUSION_TAU_S / (FUSION_TAU_S + dt)
            phi = alpha * (phi + rate[k] * dt) + (1 - alpha) * lean_gps[k]
            if speed_ms[k] < LEAN_MIN_SPEED_MS:
                phi = 0.0
            lean[k] = phi
    lean = np.clip(lean, -LEAN_MAX_DEG, LEAN_MAX_DEG)
    info.update(method="gps+gyro", axis=("-" if sign < 0 else "+") + axis, corr=round(corr, 3))
    return lean, info


def parse_rbx(filepath: str) -> Dict[str, Any]:
    meta_in, raw, bad = read_rbx(filepath)
    rec = np.frombuffer(raw, dtype=REC_DTYPE)
    if len(rec) == 0:
        raise ValueError("RBX: keine Datensätze in der Datei")

    ok = ((rec["fixflags"] & 1) == 1) & (rec["fix"] == 3) & ((rec["llflags"] & 1) == 0)
    rec = rec[ok]
    if len(rec) < 10:
        raise ValueError("RBX: zu wenige Datensätze mit GPS-Fix")

    # Zeit aus iTOW (ms der GPS-Woche), Wochenwechsel berücksichtigen
    itow = rec["itow"].astype(np.int64)
    d = np.diff(itow)
    d[d < -302_400_000] += 604_800_000
    t = np.concatenate([[0], np.cumsum(d)]) / 1000.0
    keep = np.concatenate([[True], np.diff(t) > 0])  # doppelte/rückwärts laufende Zeitstempel raus
    rec, t = rec[keep], t[keep]
    if not np.all(np.diff(t) > 0):
        order = np.argsort(t, kind="stable")
        rec, t = rec[order], t[order]

    r0 = rec[0]
    start = datetime(int(r0["year"]), int(r0["month"]), int(r0["day"]), int(r0["hour"]),
                     int(r0["minute"]), int(r0["second"]), tzinfo=timezone.utc)

    speed_ms = rec["speed"] / 1000.0
    dts = np.diff(t)
    rate_hz = float(meta_in.get("rate_hz") or round(1.0 / np.median(dts[dts < GAP_S]))) if len(dts) else 25.0
    gyro = {"x": rec["rx"] / 100.0, "y": rec["ry"] / 100.0, "z": rec["rz"] / 100.0}
    lean, lean_info = compute_lean(t, speed_ms, rec["heading"] / 1e5, gyro, rate_hz)

    dev = meta_in.get("device") or {}
    logger = " ".join(x for x in (dev.get("model") or "RaceBox", dev.get("serial") or "") if x)
    out_meta: Dict[str, Any] = {
        "DATE": start.strftime("%Y-%m-%d"),
        "DATE_UTC": start.isoformat().replace("+00:00", "Z"),
        "TIME_OF_DAY": start.strftime("%H:%M:%S") + " UTC",
        "LOGGER": logger,
        "SOURCE": "RaceBox",
        "SAMPLE_RATE_HZ": rate_hz,
        "LEAN_METHOD": lean_info["method"],
        "RACER": "",
        "VEHICLE": "",
    }
    if bad:
        out_meta["RBX_BAD_FRAMES"] = bad

    return {
        "meta": out_meta,
        "time": t,
        "lat": rec["lat"] / 1e7,
        "lon": rec["lon"] / 1e7,
        "speed": speed_ms * 3.6,                 # km/h
        "altitude": rec["alt_msl"] / 1000.0,
        "gforce_x": rec["gx"] / 1000.0,
        "gforce_y": rec["gy"] / 1000.0,
        "gforce_z": rec["gz"] / 1000.0,
        "gyro_x": gyro["x"],
        "gyro_y": gyro["y"],
        "gyro_z": gyro["z"],
        "channels": {
            "Lean_Angle": {"time": t, "data": lean, "rate": rate_hz, "unit": "°"},
        },
        "lean_info": lean_info,
        "finish_line": None,
        "source_format": "RACEBOX_RBX",
        "source_file": filepath,
    }
