"""FogCast – Server für Nebel-Umfrage, Webcam-Bilder und Bildanalyse.

Start:
    pip install flask requests pillow numpy
    export WINDY_API_KEY=...        # https://api.windy.com/keys (kostenlos)
    export ADMIN_TOKEN=geheim       # schützt /admin-Aktionen (ohne: nur von localhost)
    python server.py                # -> http://localhost:8000  und  /admin

Weitere Umgebungsvariablen:
    SNAPSHOT_INTERVAL   Minuten zwischen automatischen Bildern (Standard 10, 0 = aus)
    SNAPSHOT_NIGHT      1 = auch nachts Bilder holen (Standard 0: nur Sonne > -6°)
    PORT                Standard 8000

Was passiert:
  * Jede Stimme wird in fogcast.db gespeichert.
  * Direkt danach holt der Server von jeder aktiven Kamera ein Bild (oder nimmt eins,
    das höchstens 5 Minuten alt ist), analysiert die eingestellten Bildbereiche und
    verknüpft die Kennzahlen mit der Stimme (Tabelle vote_snapshots).
    Die Bilder selbst werden NICHT gespeichert, nur die daraus berechneten Zahlen.
  * Zusätzlich läuft tagsüber alle SNAPSHOT_INTERVAL Minuten ein Abruf -> Zeitreihe
    zum Vergleich mit der Wetterstation, auch ohne Stimmen.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_from_directory

import webcam

BASE = Path(__file__).parent
# Veränderliche Daten (Datenbank, Kamera-Einstellungen) liegen in DATA_DIR,
# im Container ein Docker-Volume, damit sie Re-Deployments überleben.
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / "fogcast.db"
CAMS_FILE = DATA_DIR / "cams.json"
if not CAMS_FILE.exists():
    shutil.copyfile(BASE / "cams.default.json", CAMS_FILE)
WINDY_KEY = os.environ.get("WINDY_API_KEY", "").strip()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
INTERVAL = int(os.environ.get("SNAPSHOT_INTERVAL", "10"))
NIGHT = os.environ.get("SNAPSHOT_NIGHT", "0") == "1"
FRESH_S = 300  # Bild jünger als 5 min wird für eine Stimme wiederverwendet
CONSENT_VERSION = "datenschutz-2026-12"   # Stand der Datenschutzerklärung, der zugestimmt wurde

VOTE_COLS = ["id", "ts", "foggy", "level", "visibility", "type", "where", "station",
             "loc_mode", "lat", "lon", "accuracy", "source", "name", "mood", "comment", "consent"]
ALLOWED = {"foggy": {"ja", "etwas", "nein"}, "where": {"draussen", "fenster"},
           "loc_mode": {"gps", "qr", "auswahl"}}
METRIC_COLS = ["mean", "contrast_fern", "edges_fern", "edges_nah", "dark_fern",
               "saturation_fern", "edge_ratio"]

app = Flask(__name__)
_lock = threading.Lock()
_player: dict[str, dict] = {}      # Player-URLs von Windy, je Kamera
_last_error: dict[str, str] = {}


# ------------------------------------------------------------------ Hilfen

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def db():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def load_cams() -> list[dict]:
    return json.loads(CAMS_FILE.read_text(encoding="utf-8"))


def save_cams(cams: list[dict]):
    CAMS_FILE.write_text(json.dumps(cams, ensure_ascii=False, indent=2), encoding="utf-8")


def active_cams() -> list[dict]:
    return [c for c in load_cams()
            if c.get("enabled") and (c.get("windy_id") if c.get("source") == "windy" else c.get("url"))]


def is_admin() -> bool:
    """Admin = richtiger Token (Header X-Admin-Token oder ?token=...).
    Ohne gesetzten ADMIN_TOKEN nur bei direktem lokalem Zugriff – NICHT hinter einem
    Reverse-Proxy (nginx/Caddy), denn dort kommen alle Anfragen von 127.0.0.1."""
    if ADMIN_TOKEN:
        given = request.headers.get("X-Admin-Token") or request.args.get("token") or ""
        return hmac.compare_digest(given, ADMIN_TOKEN)
    return (request.remote_addr in ("127.0.0.1", "::1")
            and not request.headers.get("X-Forwarded-For"))


def flat(metrics: dict) -> dict:
    r = metrics.get("rois", {})
    f, n = r.get("fern", {}), r.get("nah", {})
    return {"mean": metrics.get("gesamt", {}).get("mean"),
            "contrast_fern": f.get("contrast"), "edges_fern": f.get("edges"),
            "edges_nah": n.get("edges"), "dark_fern": f.get("dark"),
            "saturation_fern": f.get("saturation"), "edge_ratio": metrics.get("edge_ratio")}


with db() as con:
    con.executescript(f"""
    CREATE TABLE IF NOT EXISTS votes (
        id TEXT PRIMARY KEY, ts TEXT NOT NULL, received TEXT NOT NULL,
        foggy TEXT, level INTEGER, visibility TEXT, type TEXT, "where" TEXT,
        station TEXT, loc_mode TEXT, lat REAL, lon REAL, accuracy INTEGER,
        source TEXT, name TEXT, mood INTEGER, comment TEXT, consent TEXT);
    CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, cam_id TEXT NOT NULL,
        fetched TEXT NOT NULL, taken TEXT, sha1 TEXT, path TEXT, sun_elev REAL,
        {", ".join(c + " REAL" for c in METRIC_COLS)}, metrics TEXT);
    CREATE INDEX IF NOT EXISTS snap_cam_time ON snapshots(cam_id, fetched);
    CREATE TABLE IF NOT EXISTS vote_snapshots (
        vote_id TEXT, snapshot_id INTEGER, cam_id TEXT, delta_s INTEGER,
        PRIMARY KEY (vote_id, cam_id));
    """)
    _cols = [r[1] for r in con.execute("PRAGMA table_info(votes)")]
    for _c, _t in (("name", "TEXT"), ("mood", "INTEGER"), ("consent", "TEXT")):       # ältere Datenbank nachrüsten
        if _c not in _cols:
            con.execute(f"ALTER TABLE votes ADD COLUMN {_c} {_t}")


# ------------------------------------------------------------------ Bilder holen

def snapshot(cam: dict) -> int:
    """Bild holen und analysieren. Gespeichert werden NUR die Kennzahlen, nicht das Bild.
    Gibt die snapshot-ID zurück.
    Ist das Bild identisch mit dem letzten (Kamera hat nicht aktualisiert),
    wird kein neuer Eintrag angelegt."""
    data, taken, extra = webcam.fetch_image(cam, WINDY_KEY)
    if extra.get("player"):
        _player[cam["id"]] = extra["player"]
    h = webcam.sha1(data)
    t = now_utc()
    with _lock, db() as con:
        last = con.execute("SELECT id, sha1 FROM snapshots WHERE cam_id=? ORDER BY id DESC LIMIT 1",
                           (cam["id"],)).fetchone()
        if last and last["sha1"] == h:
            return last["id"]
        m = webcam.analyze(data, cam.get("rois", []))
        m["rois_def"] = cam.get("rois", [])         # welche Bereiche für diese Werte galten
        f = flat(m)
        when = datetime.fromisoformat(taken) if taken else t
        cur = con.execute(
            f"INSERT INTO snapshots (cam_id, fetched, taken, sha1, path, sun_elev, "
            f"{', '.join(METRIC_COLS)}, metrics) VALUES (?,?,?,?,?,?,{','.join('?' * len(METRIC_COLS))},?)",
            [cam["id"], t.isoformat(), taken, h, None, webcam.sun_elevation(when)]
            + [f[c] for c in METRIC_COLS] + [json.dumps(m)])
        return cur.lastrowid


def fresh_snapshot(cam: dict) -> int:
    with db() as con:
        row = con.execute("SELECT id, fetched FROM snapshots WHERE cam_id=? ORDER BY id DESC LIMIT 1",
                          (cam["id"],)).fetchone()
    if row and (now_utc() - datetime.fromisoformat(row["fetched"])).total_seconds() < FRESH_S:
        return row["id"]
    return snapshot(cam)


def snapshot_all(fresh_ok=False) -> dict:
    res = {}
    for cam in active_cams():
        try:
            res[cam["id"]] = {"ok": True, "snapshot": (fresh_snapshot if fresh_ok else snapshot)(cam)}
            _last_error.pop(cam["id"], None)
        except Exception as e:                      # Netz, API-Key, Kamera offline …
            _last_error[cam["id"]] = f"{now_utc():%d.%m. %H:%M} UTC: {e}"
            res[cam["id"]] = {"ok": False, "error": str(e)}
    return res


def link_vote(vote_id: str, received: datetime):
    res = snapshot_all(fresh_ok=True)
    with db() as con:
        for cam_id, r in res.items():
            if not r["ok"]:
                continue
            s = con.execute("SELECT fetched, taken FROM snapshots WHERE id=?", (r["snapshot"],)).fetchone()
            ref = datetime.fromisoformat(s["taken"] or s["fetched"])
            con.execute("INSERT OR REPLACE INTO vote_snapshots VALUES (?,?,?,?)",
                        (vote_id, r["snapshot"], cam_id, int((ref - received).total_seconds())))


RETENTION_DAYS = 365   # laut Datenschutzerklärung: Name, Kommentar, genaue Koordinaten nach 1 Jahr weg


def anonymize_old() -> int:
    """Einträge älter als RETENTION_DAYS anonymisieren: Name und Kommentar löschen,
    Koordinaten auf ca. 1 km runden, GPS-Genauigkeit löschen. Rest bleibt für die Forschung."""
    cutoff = (now_utc() - timedelta(days=RETENTION_DAYS)).isoformat()
    with _lock, db() as con:
        cur = con.execute(
            "UPDATE votes SET name = NULL, comment = NULL, accuracy = NULL, "
            "lat = ROUND(lat, 2), lon = ROUND(lon, 2) "
            "WHERE received < ? AND (name IS NOT NULL OR comment IS NOT NULL OR accuracy IS NOT NULL "
            "OR lat != ROUND(lat, 2) OR lon != ROUND(lon, 2))", (cutoff,))
        return cur.rowcount


def retention_loop():
    while True:
        try:
            n = anonymize_old()
            if n:
                print(f"Datenschutz: {n} Einträge älter als {RETENTION_DAYS} Tage anonymisiert")
        except Exception as e:
            print("Anonymisierung fehlgeschlagen:", e)
        time.sleep(6 * 3600)


def scheduler():
    while INTERVAL > 0:
        if NIGHT or webcam.sun_elevation(now_utc()) > -6:
            snapshot_all()
        time.sleep(INTERVAL * 60)


# ------------------------------------------------------------------ Seiten

@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.get("/health-check")
def health():
    return "success"


@app.get("/datenschutz")
def datenschutz():
    return send_from_directory(BASE, "datenschutz.html")


@app.get("/admin")
def admin():
    return send_from_directory(BASE, "admin.html")


@app.get("/qrcode.js")
def qrlib():
    return send_from_directory(BASE, "qrcode.js")


@app.get("/api/cams/<cam_id>/preview")
def cam_preview(cam_id):
    """Aktuelles Kamerabild für die Admin-Seite (zum Einzeichnen der Bereiche).
    Wird live durchgereicht und NICHT gespeichert."""
    if not is_admin():
        abort(403)
    cam = next((c for c in load_cams() if c["id"] == cam_id), None)
    if not cam:
        abort(404)
    try:
        data, _, _ = webcam.fetch_image(cam, WINDY_KEY)
    except Exception as e:
        return jsonify(error=str(e)), 502
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ Umfrage-API

@app.post("/api/votes")
def add_vote():
    v = request.get_json(silent=True) or {}
    try:
        level = int(v.get("level", -1))
        assert 0 <= level <= 5                      # 0 = kein Nebel, 1–5 Sterne
        v["foggy"] = "nein" if level == 0 else ("etwas" if level <= 2 else "ja")
        for k, ok in ALLOWED.items():
            assert v.get(k) in ok
        lat, lon = float(v["lat"]), float(v["lon"])
        assert v.get("id")
        # Stimmung: -2 (deutlich schlechter) … +2 (deutlich besser), freiwillig
        mood = None if v.get("mood") in (None, "") else int(v["mood"])
        assert mood is None or -2 <= mood <= 2
        assert v.get("consent") is True             # Einwilligung laut Datenschutzerklärung
    except Exception:
        return jsonify(error="ungültige Daten"), 400
    row = {c: v.get(c) for c in VOTE_COLS}
    row.update(consent=CONSENT_VERSION, level=level, lat=lat, lon=lon, mood=mood if level > 0 else None, comment=str(v.get("comment") or "")[:300],
               name=" ".join(str(v.get("name") or "").split())[:40])
    if not row["name"]:
        return jsonify(error="Name fehlt"), 400
    received = now_utc()
    with db() as con:
        con.execute(f'INSERT OR IGNORE INTO votes ({",".join(chr(34) + c + chr(34) for c in VOTE_COLS)}, received) '
                    f'VALUES ({",".join("?" * len(VOTE_COLS))}, ?)',
                    [row[c] for c in VOTE_COLS] + [received.isoformat()])
    threading.Thread(target=link_vote, args=(row["id"], received), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/votes")
def list_votes():
    days = min(int(request.args.get("days", 7)), 365)
    since = (now_utc() - timedelta(days=days)).isoformat()
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM votes WHERE received >= ? ORDER BY received", (since,))]
    if not is_admin():
        # Öffentlich nur, was die Umfrage-Seite für die Statistik braucht:
        # kein Name, kein Kommentar, Koordinaten auf ca. 1 km gerundet.
        rows = [{"id": r["id"], "ts": r["ts"], "received": r["received"], "level": r["level"],
                 "foggy": r["foggy"], "type": r["type"], "station": r["station"],
                 "lat": round(r["lat"], 2) if r["lat"] is not None else None,
                 "lon": round(r["lon"], 2) if r["lon"] is not None else None} for r in rows]
    return jsonify(rows)


# ------------------------------------------------------------------ Webcam-API

@app.get("/api/cams")
def cams():
    out = []
    with db() as con:
        for c in load_cams():
            last = con.execute("SELECT * FROM snapshots WHERE cam_id=? ORDER BY id DESC LIMIT 1",
                               (c["id"],)).fetchone()
            pl = _player.get(c["id"], {})
            out.append({**{k: c.get(k) for k in ("id", "name", "source", "windy_id", "enabled", "rois")},
                        "player": pl.get("day") or (f"https://webcams.windy.com/webcams/public/embed/player/{c['windy_id']}/day"
                                                    if c.get("windy_id") else None),
                        "link": f"https://www.windy.com/webcams/{c['windy_id']}" if c.get("windy_id") else c.get("url"),
                        "latest": {k: last[k] for k in last.keys() if k != "metrics"} if last else None,
                        "error": _last_error.get(c["id"])})
    return jsonify(out)


@app.put("/api/cams/<cam_id>")
def update_cam(cam_id):
    """ROIs (und optional enabled/windy_id/url) ändern. Gilt für alle NEUEN Bilder –
    alte Werte bleiben, da keine Bilder gespeichert werden."""
    if not is_admin():
        abort(403)
    body = request.get_json(silent=True) or {}
    cams_ = load_cams()
    cam = next((c for c in cams_ if c["id"] == cam_id), None)
    if not cam:
        abort(404)
    if "rois" in body:
        rois = []
        for r in body["rois"]:
            x, y, w, h = (min(max(float(r[k]), 0), 1) for k in ("x", "y", "w", "h"))
            rois.append({"name": str(r["name"])[:20], "x": round(x, 4), "y": round(y, 4),
                         "w": round(min(w, 1 - x), 4), "h": round(min(h, 1 - y), 4)})
        cam["rois"] = rois
    for k in ("enabled", "windy_id", "url", "name"):
        if k in body:
            cam[k] = body[k]
    save_cams(cams_)
    return jsonify(ok=True)


@app.post("/api/snapshots/fetch")
def fetch_now():
    if not is_admin():
        abort(403)
    return jsonify(snapshot_all())


@app.get("/api/snapshots")
def list_snapshots():
    hours = min(int(request.args.get("hours", 48)), 24 * 60)
    since = (now_utc() - timedelta(hours=hours)).isoformat()
    q, args = "SELECT * FROM snapshots WHERE fetched >= ?", [since]
    if request.args.get("cam"):
        q += " AND cam_id = ?"
        args.append(request.args["cam"])
    with db() as con:
        rows = con.execute(q + " ORDER BY fetched", args).fetchall()
    return jsonify([{k: r[k] for k in r.keys() if k != "metrics"} | {"metrics": json.loads(r["metrics"] or "{}")}
                    for r in rows])


# ------------------------------------------------------------------ Export

def csv_response(header, rows, name):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/api/export.csv")
def export_votes():
    if not is_admin():
        abort(403)
    """Eine Zeile pro Stimme, dahinter je Kamera: Zeitabstand, Sonnenhöhe, Kennzahlen."""
    cam_ids = [c["id"] for c in load_cams()]
    per_cam = ["delta_s", "sun_elev"] + METRIC_COLS
    header = ["received"] + VOTE_COLS + [f"{c}__{k}" for c in cam_ids for k in per_cam]
    rows = []
    with db() as con:
        for v in con.execute("SELECT * FROM votes ORDER BY received"):
            links = {r["cam_id"]: r for r in con.execute(
                "SELECT vs.cam_id, vs.delta_s, s.* FROM vote_snapshots vs JOIN snapshots s ON s.id = vs.snapshot_id "
                "WHERE vs.vote_id = ?", (v["id"],))}
            row = [v["received"]] + [v[c] for c in VOTE_COLS]
            for c in cam_ids:
                s = links.get(c)
                row += ([s["delta_s"], s["sun_elev"]] + [s[k] for k in METRIC_COLS]) if s else [""] * len(per_cam)
            rows.append(row)
    return csv_response(header, rows, "fogcast_umfrage.csv")


@app.get("/api/snapshots.csv")
def export_snapshots():
    if not is_admin():
        abort(403)
    cols = ["id", "cam_id", "fetched", "taken", "sun_elev"] + METRIC_COLS
    with db() as con:
        rows = [[r[c] for c in cols] for r in con.execute(f"SELECT {','.join(cols)} FROM snapshots ORDER BY fetched")]
    return csv_response(cols, rows, "fogcast_webcam_zeitreihe.csv")


# ------------------------------------------------------------------ Start
# Läuft sowohl bei "python server.py" als auch unter gunicorn.
# Unter gunicorn genau EINEN Worker verwenden (-w 1 --threads 8), sonst
# startet der Bild-Abruf mehrfach.
if not WINDY_KEY:
    print("Hinweis: WINDY_API_KEY nicht gesetzt – Windy-Kameras liefern keine Bilder.")
if not ADMIN_TOKEN:
    print("WARNUNG: ADMIN_TOKEN nicht gesetzt – Admin-Funktionen nur bei direktem lokalem Zugriff.")
threading.Thread(target=scheduler, daemon=True).start()
threading.Thread(target=retention_loop, daemon=True).start()

if __name__ == "__main__":
    # use_reloader=False, sonst startet der Scheduler doppelt
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False, use_reloader=False)
