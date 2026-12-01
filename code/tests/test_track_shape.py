"""v23.24 — Streckenform exportieren (track_shape.py, Admin-Tab /admin?tab=tracks).

Synthetische Runde: Mugello (tests/fixtures/mugello.geojson) mit 20 Hz abgefahren, GPS-Rauschen ±1,5 m,
Rundenbeginn mitten auf der Strecke. Geprüft: Länge, Start/Ziel, Fahrtrichtung, Abstand der Punkte,
Fehlerfälle und die Admin-Route (Rechte, Vorschau, Download).
"""
import json
import math
import random
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import track_shape as ts  # noqa: E402

REF_LEN = 5243.0


def mugello_lap(start_frac=0.37, noise=1.5, hz=20, speed=45.0, seed=1, gap_m=0.0):
    """Lat/Lon-Arrays einer Runde, Start bei start_frac der Runde; gap_m: so viele Meter fehlen am Ende."""
    geo = json.loads((HERE / "fixtures" / "mugello.geojson").read_text())
    coords = geo["features"][0]["geometry"]["coordinates"][:-1]
    p = ts.Proj(coords[0][1], coords[0][0])
    xy = [p.xy(lat, lon) for lon, lat in coords]
    ring = xy + [xy[0]]
    cum = [0.0]
    for i in range(1, len(ring)):
        cum.append(cum[-1] + math.dist(ring[i - 1], ring[i]))
    L = cum[-1]
    rnd = random.Random(seed)
    lat, lon = [], []
    m, step = 0.0, speed / hz
    while m <= L - gap_m:
        s = (start_frac * L + m) % L
        j = max(k for k in range(len(cum) - 1) if cum[k] <= s)
        f = (s - cum[j]) / (cum[j + 1] - cum[j])
        x = ring[j][0] + f * (ring[j + 1][0] - ring[j][0]) + rnd.gauss(0, noise)
        y = ring[j][1] + f * (ring[j + 1][1] - ring[j][1]) + rnd.gauss(0, noise)
        a, o = p.ll(x, y)
        lat.append(a); lon.append(o)
        m += step
    return lat, lon, p, ring, cum


class TestLine(unittest.TestCase):
    def test_line_from_lap(self):
        lat, lon, p, ring, cum = mugello_lap()
        line, total = ts.lap_line(lat, lon)
        self.assertLess(abs(total - REF_LEN) / REF_LEN, 0.01, total)
        # Start/Ziel = erster Punkt der Runde
        a = p.xy(*line[0]); b = p.xy(lat[0], lon[0])
        self.assertLess(math.dist(a, b), 5)
        # gleichmäßig ~5 m, geschlossen
        q = [p.xy(*x) for x in line]
        steps = [math.dist(q[i], q[(i + 1) % len(q)]) for i in range(len(q))]
        self.assertTrue(all(4.0 < d < 6.0 for d in steps), (min(steps), max(steps)))
        # Fahrtrichtung: Punkt 20 (≈100 m) liegt in der Richtung, in die auch die Runde fährt
        c = p.xy(lat[int(100 / 45 * 20)], lon[int(100 / 45 * 20)])
        self.assertLess(math.dist(q[20], c), 15)
        # nah an der echten Linie (Rauschen geglättet)
        def seg_dist(pt, a, b):
            vx, vy = b[0] - a[0], b[1] - a[1]
            L2 = vx * vx + vy * vy or 1e-9
            f = max(0.0, min(1.0, ((pt[0] - a[0]) * vx + (pt[1] - a[1]) * vy) / L2))
            return math.dist(pt, (a[0] + f * vx, a[1] + f * vy))

        def off(pt):
            return min(seg_dist(pt, ring[i], ring[i + 1]) for i in range(len(ring) - 1))
        self.assertLess(max(off(x) for x in q), 3)

    def test_numpy_arrays_and_zero_points(self):
        import numpy as np
        lat, lon, *_ = mugello_lap()
        lat = np.array([0.0] * 5 + lat); lon = np.array([0.0] * 5 + lon)
        line, total = ts.lap_line(lat, lon)
        self.assertLess(abs(total - REF_LEN) / REF_LEN, 0.01)

    def test_not_closed(self):
        lat, lon, *_ = mugello_lap(gap_m=400)
        with self.assertRaises(ts.ShapeError) as cm:
            ts.lap_line(lat, lon)
        self.assertEqual(cm.exception.args[0], "admin.trk.err_not_closed")

    def test_too_few(self):
        with self.assertRaises(ts.ShapeError):
            ts.lap_line([48.0] * 5, [9.0] * 5)

    def test_export_format(self):
        lat, lon, *_ = mugello_lap()
        exp = ts.build_export({"id": 7, "lap_number": 3, "duration_s": 105.2, "track": "Mugello", "driver": "Stefan",
                               "bike": "CBR", "session_date": "2026-09-13", "original_filename": "x.SES",
                               "lap_data": {"lat": lat, "lon": lon}})
        self.assertEqual((exp["format"], exp["version"], exp["name"]), ("racedat-track-shape", 1, "Mugello"))
        self.assertTrue(exp["svg"].startswith("<svg") and "viewBox" in exp["svg"])
        self.assertEqual(exp["source"]["driver"], "Stefan")
        self.assertEqual(len(exp["line"]), round(exp["length_m"] / 5))
        self.assertEqual(ts.export_filename(exp), "mugello-2026-09-13.racedat-track.json")
        back = json.loads(ts.export_bytes(exp))
        self.assertEqual(back["line"][0], exp["line"][0])


class _Server:
    def __init__(self):
        import webserver
        self.tmpdir = tempfile.mkdtemp(prefix="racedat-test-trackshape-")
        webserver.AppState.init(Path(self.tmpdir))
        from http.server import ThreadingHTTPServer
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), webserver.WebHandler)
        self.port = self.srv.server_address[1]
        self.thr = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thr.start()

    def stop(self):
        self.srv.shutdown(); self.srv.server_close(); self.thr.join(timeout=2)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def request(self, method, path, body=None, headers=None):
        c = HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse(); data = r.read()
        out = {"status": r.status, "headers": dict(r.getheaders()), "body": data}
        c.close()
        return out

    def login(self, email, pw):
        body = f"email={email}&password={pw}".encode()
        r = self.request("POST", "/login", body=body, headers={"Content-Type": "application/x-www-form-urlencoded",
                                                                  "Content-Length": str(len(body))})
        m = re.match(r"([^=]+)=([^;]+);", r["headers"].get("Set-Cookie", ""))
        return f"{m.group(1)}={m.group(2)}"


class TestRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import webserver
        cls.srv = _Server()
        db = webserver.AppState.db
        db.create_user(email="admin@x.de", password="secret123", is_admin=True)
        db.create_user(email="user@x.de", password="secret123")
        lat, lon, *_ = mugello_lap()
        sid = db.create_session(original_filename="m.SES", file_path="/tmp/m", driver="Stefan", bike="CBR",
                                track="Mugello", session_date="2026-09-13", format="ses")
        cls.lap = db.add_lap(sid, 2, 105.2, {"lat": lat, "lon": lon, "time": list(range(len(lat))),
                                             "speed": [160.0] * len(lat), "distance": list(range(len(lat))),
                                             "duration": 105.2, "total_distance": 5243.0, "extra_channels": {}})
        lat2, lon2, *_ = mugello_lap(gap_m=500)
        cls.bad = db.add_lap(sid, 3, 99.0, {"lat": lat2, "lon": lon2, "extra_channels": {}})
        cls.A = {"Cookie": cls.srv.login("admin@x.de", "secret123")}
        cls.U = {"Cookie": cls.srv.login("user@x.de", "secret123")}

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_admin_tab(self):
        r = self.srv.request("GET", "/admin?tab=tracks", headers=self.A)
        self.assertEqual(r["status"], 200)
        body = r["body"].decode()
        self.assertIn('id="ts-list"', body)
        self.assertNotIn("@@", body)

    def test_svg_and_download(self):
        r = self.srv.request("GET", f"/admin?tab=tracks&lap={self.lap}&fmt=svg", headers=self.A)
        self.assertEqual(r["status"], 200)
        self.assertTrue(r["body"].startswith(b"<svg"))
        r = self.srv.request("GET", f"/admin?tab=tracks&lap={self.lap}&fmt=json", headers=self.A)
        self.assertEqual(r["status"], 200)
        self.assertIn('filename="mugello-2026-09-13.racedat-track.json"', r["headers"]["Content-Disposition"])
        exp = json.loads(r["body"])
        self.assertEqual(exp["format"], "racedat-track-shape")
        self.assertLess(abs(exp["length_m"] - REF_LEN) / REF_LEN, 0.01)

    def test_errors_and_rights(self):
        self.assertEqual(self.srv.request("GET", f"/admin?tab=tracks&lap={self.bad}", headers=self.A)["status"], 422)
        self.assertEqual(self.srv.request("GET", "/admin?tab=tracks&lap=999999", headers=self.A)["status"], 404)
        self.assertEqual(self.srv.request("GET", "/admin?tab=tracks&lap=x", headers=self.A)["status"], 400)
        self.assertEqual(self.srv.request("GET", f"/admin?tab=tracks&lap={self.lap}&fmt=json", headers=self.U)["status"], 404)
        self.assertIn(self.srv.request("GET", f"/admin?tab=tracks&lap={self.lap}&fmt=json")["status"], (302, 303))


if __name__ == "__main__":
    unittest.main()
