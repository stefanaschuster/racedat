"""v23.24 — Streckenform aus einer Runde exportieren (für race-tracker).

Aus der GPS-Spur einer Runde entsteht eine Datei mit
  - der Rundenlinie als GPS-Punkte etwa alle 5 m, beginnend an der Start/Ziel-Linie
    (Rundenbeginn laut Rundenerkennung) und in Fahrtrichtung,
  - einem schematischen SVG der Strecke (gleiche Darstellung wie in race-tracker),
  - Angaben zur Herkunft (Strecke, Fahrer, Bike, Datum, Rundenzeit).

race-tracker importiert die Datei (Verwaltung → Strecken) und nutzt die Linie für Live-Karte
und Video-Overlay. Format: JSON, "format": "racedat-track-shape", "version": 1.
Keine Abhängigkeiten außer der Standardbibliothek (die Rundendaten dürfen numpy-Arrays sein).
"""
import json
import math
import re
from datetime import datetime, timezone

FORMAT = "racedat-track-shape"
FORMAT_VERSION = 1
STEP_M = 5.0              # Abstand der Linienpunkte
SMOOTH_M = 10.0           # GPS-Rauschen glätten: gleitender Mittelwert über ±10 m Weg
MAX_GAP_M = 60.0          # Abstand Rundenende ↔ Rundenbeginn, sonst gilt die Runde als nicht geschlossen
MIN_LAP_M, MAX_LAP_M = 300.0, 30000.0
R_EARTH = 6371008.8


class ShapeError(ValueError):
    """Runde taugt nicht als Streckenform; args[0] ist ein Textschlüssel (texts.json)."""


# ---------------------------------------------------------------- Projektion

class Proj:
    """Lokale Projektion (gleichabständig um den Mittelpunkt), Meter."""

    def __init__(self, lat0, lon0):
        self.lat0, self.lon0 = lat0, lon0
        self.k = math.cos(math.radians(lat0))

    def xy(self, lat, lon):
        return (math.radians(lon - self.lon0) * self.k * R_EARTH, math.radians(lat - self.lat0) * R_EARTH)

    def ll(self, x, y):
        return (self.lat0 + math.degrees(y / R_EARTH), self.lon0 + math.degrees(x / (self.k * R_EARTH)))


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _resample_open(xy, step):
    """Polylinie (offen) in gleichmäßigen Abständen abtasten; Rückgabe inkl. Endpunkt."""
    cum = [0.0]
    for i in range(1, len(xy)):
        cum.append(cum[-1] + _dist(xy[i - 1], xy[i]))
    total = cum[-1]
    n = max(2, int(round(total / step)))
    out, j = [], 0
    for k in range(n + 1):
        target = total * k / n
        while j < len(cum) - 2 and cum[j + 1] < target:
            j += 1
        seg = cum[j + 1] - cum[j]
        f = (target - cum[j]) / seg if seg else 0.0
        out.append((xy[j][0] + f * (xy[j + 1][0] - xy[j][0]), xy[j][1] + f * (xy[j + 1][1] - xy[j][1])))
    return out, total


# ---------------------------------------------------------------- Linie aus der Runde

def lap_line(lat, lon):
    """GPS-Spur einer Runde → (Linie [(lat, lon), ...] alle ~5 m, offen; Länge in m).

    Die Linie beginnt am ersten Punkt der Runde (Start/Ziel) und läuft in Fahrtrichtung.
    Ungültige Punkte (0/0, NaN) und Stillstand werden übergangen.
    """
    pts = []
    for a, o in zip(lat, lon):
        try:
            a, o = float(a), float(o)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(a) and math.isfinite(o)) or (a == 0 and o == 0) or not (-90 <= a <= 90 and -180 <= o <= 180):
            continue
        pts.append((a, o))
    if len(pts) < 20:
        raise ShapeError("admin.trk.err_no_gps")
    proj = Proj(pts[0][0], pts[0][1])
    xy = [proj.xy(a, o) for a, o in pts]
    clean = [xy[0]]
    for p in xy[1:]:
        if _dist(p, clean[-1]) > 0.2:           # doppelte Punkte / Stillstand weg
            clean.append(p)
    if len(clean) < 20:
        raise ShapeError("admin.trk.err_no_gps")
    gap = _dist(clean[0], clean[-1])
    if gap > MAX_GAP_M:
        raise ShapeError("admin.trk.err_not_closed")
    # GPS-Rauschen glätten: gleitender Mittelwert über ±SMOOTH_M Weg (ringförmig). Den Punktabstand
    # aus einer leicht vorgeglätteten Linie schätzen – das Zickzack der Rohpunkte macht die Runde sonst länger
    n = len(clean)

    def box(pts, k):
        out = []
        for i in range(n):
            sx = sy = 0.0
            for j in range(-k, k + 1):
                p = pts[(i + j) % n]
                sx += p[0]; sy += p[1]
            out.append((sx / (2 * k + 1), sy / (2 * k + 1)))
        return out

    pre = box(clean, 2)
    spacing = sum(_dist(pre[i], pre[(i + 1) % n]) for i in range(n)) / n
    smooth = box(clean, max(1, min(50, int(round(SMOOTH_M / max(spacing, 0.1))))))
    line, total = _resample_open(smooth + [smooth[0]], STEP_M)
    if not (MIN_LAP_M <= total <= MAX_LAP_M):
        raise ShapeError("admin.trk.err_length")
    line = line[:-1]
    return [(round(a, 7), round(o, 7)) for a, o in (proj.ll(x, y) for x, y in line)], total


# ---------------------------------------------------------------- Schema (wie race-tracker trackgeo.schematic)

def _dp_simplify(pts, eps):
    if len(pts) < 4:
        return pts
    far = max(range(len(pts)), key=lambda i: _dist(pts[0], pts[i]))

    def rec(seq):
        if len(seq) < 3:
            return seq
        a, b = seq[0], seq[-1]
        L = _dist(a, b) or 1e-9
        best, bi = -1, 0
        for i in range(1, len(seq) - 1):
            p = seq[i]
            d = abs((b[0] - a[0]) * (a[1] - p[1]) - (a[0] - p[0]) * (b[1] - a[1])) / L
            if d > best:
                best, bi = d, i
        if best <= eps:
            return [a, b]
        return rec(seq[:bi + 1])[:-1] + rec(seq[bi:])

    first = rec(pts[:far + 1])
    second = rec(pts[far:] + [pts[0]])
    return first[:-1] + second[:-1]


def _chaikin(pts, n=3):
    for _ in range(n):
        out = []
        for i in range(len(pts)):
            a, b = pts[i], pts[(i + 1) % len(pts)]
            out += [(0.75 * a[0] + 0.25 * b[0], 0.75 * a[1] + 0.25 * b[1]),
                    (0.25 * a[0] + 0.75 * b[0], 0.25 * a[1] + 0.75 * b[1])]
        pts = out
    return pts


def _auto_rotation(xy):
    best, ba = None, 0
    for a in range(0, 180, 2):
        r = math.radians(a)
        c, s = math.cos(r), math.sin(r)
        xs = [x * c - y * s for x, y in xy]
        ys = [x * s + y * c for x, y in xy]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        score = (w / h if h else 99) - 0.002 * min(a, 180 - a)
        if best is None or score > best:
            best, ba = score, a
    return ba


def _flag(sx, sy, dx, dy, nx, ny):
    cells, size = [], 6.5
    for i in range(6):
        for j in range(2):
            u, v = (i - 3) * size, (j - 1) * size
            x0, y0 = sx + nx * u + dx * v, sy + ny * u + dy * v
            corner = [(x0, y0), (x0 + nx * size, y0 + ny * size),
                      (x0 + nx * size + dx * size, y0 + ny * size + dy * size), (x0 + dx * size, y0 + dy * size)]
            fill = "#ffffff" if (i + j) % 2 else "#111111"
            cells.append(f'<path d="M{" L".join(f"{a:.1f},{b:.1f}" for a, b in corner)} Z" fill="{fill}"/>')
    return "".join(cells)


def schematic_svg(line, width=1000, margin=60):
    """Schematisches SVG der Runde: geglättete Linie, Zielflagge, Pfeil in Fahrtrichtung."""
    proj = Proj(sum(p[0] for p in line) / len(line), sum(p[1] for p in line) / len(line))
    xy = [proj.xy(*p) for p in line]
    xy = [(x, -y) for x, y in xy]
    r = math.radians(_auto_rotation(xy))
    c, s = math.cos(r), math.sin(r)
    xy = [(x * c - y * s, x * s + y * c) for x, y in xy]
    xs, ys = [p[0] for p in xy], [p[1] for p in xy]
    w, h = (max(xs) - min(xs)) or 1, (max(ys) - min(ys)) or 1
    scale = (width - 2 * margin) / max(w, h * 1.6)
    vw, vh = int(round(w * scale + 2 * margin)), int(round(h * scale + 2 * margin))
    pts = [((x - min(xs)) * scale + margin, (y - min(ys)) * scale + margin) for x, y in xy]
    smooth = _chaikin(_dp_simplify(pts, max(1.0, 0.0035 * math.hypot(vw, vh))), 3)
    d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in smooth) + " Z"
    sx, sy = pts[0]
    k = min(len(pts) - 1, max(2, len(pts) // 200))
    dx, dy = pts[k][0] - sx, pts[k][1] - sy
    L = math.hypot(dx, dy) or 1
    dx, dy = dx / L, dy / L
    sx, sy = min(smooth, key=lambda p: (p[0] - sx) ** 2 + (p[1] - sy) ** 2)
    nx, ny = -dy, dx
    ax, ay = sx + dx * 60, sy + dy * 60
    arrow = (f'<path d="M{ax + dx * 22:.1f},{ay + dy * 22:.1f} L{ax - dx * 10 + nx * 14:.1f},{ay - dy * 10 + ny * 14:.1f} '
             f'L{ax - dx * 10 - nx * 14:.1f},{ay - dy * 10 - ny * 14:.1f} Z" fill="#ff5a1f" stroke="#0f1215" stroke-width="2"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw} {vh}" width="{vw}" height="{vh}">'
            f'<path d="{d}" fill="none" stroke="#0f1215" stroke-width="30" stroke-linejoin="round"/>'
            f'<path d="{d}" fill="none" stroke="#5b636e" stroke-width="21" stroke-linejoin="round"/>'
            f'<path d="{d}" fill="none" stroke="#c9ced6" stroke-width="2" stroke-linejoin="round" '
            f'stroke-dasharray="10 12" opacity=".5"/>{_flag(sx, sy, dx, dy, nx, ny)}{arrow}</svg>')


# ---------------------------------------------------------------- Export

def build_export(lap: dict) -> dict:
    """lap: Ergebnis von DB.get_lap() (mit lap_data, track, driver, bike, session_date, duration_s)."""
    ld = lap.get("lap_data") or {}
    line, total = lap_line(ld.get("lat", []), ld.get("lon", []))
    return {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "name": (lap.get("track") or "").strip() or "Strecke",
        "length_m": round(total, 1),
        "step_m": STEP_M,
        "line": [list(p) for p in line],
        "svg": schematic_svg(line),
        "source": {
            "app": "racedat",
            "lap_id": lap.get("id"),
            "lap_number": lap.get("lap_number"),
            "lap_time_s": lap.get("duration_s"),
            "driver": lap.get("driver") or "",
            "bike": lap.get("bike") or "",
            "date": lap.get("session_date") or "",
            "file": lap.get("original_filename") or "",
        },
        "exported": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def export_filename(exp: dict) -> str:
    base = "-".join(x for x in (exp["name"], exp["source"].get("date", "")) if x)
    base = re.sub(r"[^\w.-]+", "-", base.lower()).strip("-") or "strecke"
    return f"{base}.racedat-track.json"


def export_bytes(exp: dict) -> bytes:
    return json.dumps(exp, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
