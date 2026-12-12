# Fog-Survey

User survey for a shared **definition of fog** in Konstanz. People rate how foggy it is right now (no fog or 1–5 stars), what it looks like and where they are. With every vote the server analyses current webcam images (brightness, contrast, edges, haze) and stores these numbers next to the vote, so perceived fog can be compared with image measurements and the weather station.

Part of [FogCast](https://github.com/FogCast-Konstanz/FogCast). Deployed with the FogCast Ansible playbook.

| | |
|---|---|
| Survey | https://fogcast.in.htwg-konstanz.de/umfrage/ |
| Admin (webcam regions, export) | https://fogcast.in.htwg-konstanz.de/umfrage/admin |
| Container | `fogcast-survey` (port 8000, network `proxy-net`) |
| Route | nginx in [Infrastructure](https://github.com/FogCast-Konstanz/Infrastructure): `/umfrage/` → `fogcast-survey:8000/` |

## What it does

- **Pop-up** on the first visit of the day: "How foggy is it right now?" (no fog / 1–5 stars).
- **Form**: fog rating, kind of fog, effect on mood (optional, -2…+2), location (browser GPS or a list of places in Konstanz), name (nickname is fine), comment.
- **QR codes** per location for posters: the location is pre-filled when scanned (`?ort=htwg&src=qr`).
- **Webcam analysis** (`webcam.py`): per configured image region (`fern` = far, `nah` = near) mean brightness, contrast, Sobel edge strength, dark channel, saturation, plus `edge_ratio = edges(fern)/edges(nah)` as a visibility indicator. Sun elevation is stored to filter night images. **Images are not stored**, only the numbers.
- **Admin page** (`/umfrage/admin`, needs `ADMIN_TOKEN`): draw regions on the live image, see the metrics and a 48 h chart, download CSV.

## Configuration and secrets

`.env` next to `compose.yaml` on the server (see `.env.example`, never commit it):

| Variable | Meaning |
|---|---|
| `WINDY_API_KEY` | key for the Windy Webcams API v3 (free: https://api.windy.com/keys) |
| `ADMIN_TOKEN` | password for the admin functions; **without it the admin functions are locked** |
| `SNAPSHOT_INTERVAL` | minutes between automatic analyses (default 10, `0` = off) |
| `SNAPSHOT_NIGHT` | `1` = also analyse at night (default `0`) |

The `.env` is optional for the container to start (so a missing file never breaks the deployment of the other services), but without it there is no webcam analysis and no admin access.

## Data

Stored in the Docker volume `survey-data` (`/home/app/data` in the container), survives re-deployments:

- `fogcast.db` (SQLite): tables `votes`, `snapshots` (metrics per analysed image), `vote_snapshots` (link vote ↔ analysis)
- `cams.json`: webcams and their regions (edited on the admin page; default: `backend/cams.default.json`)

Public `GET api/votes` only returns rating, kind, place and time (no name, no comment, coordinates rounded to ~1 km). Full data only with the admin token:

- `api/export.csv?token=…` – one row per vote with the webcam metrics of every camera
- `api/snapshots.csv?token=…` – complete webcam time series

Backup:
```bash
docker exec fogcast-survey python -c "import sqlite3; sqlite3.connect('/home/app/data/fogcast.db').backup(sqlite3.connect('/home/app/data/backup.db'))"
docker cp fogcast-survey:/home/app/data/backup.db ./fogcast-survey-$(date +%F).db
```

## Local development

```bash
cd backend
pip install -r requirements.txt
python server.py            # http://localhost:8000  and  /admin
```

or with Docker (network `proxy-net` must exist, see FogCast README):
```bash
docker compose up --build
```

## Notes

- gunicorn runs with **one worker** (`-w 1 --threads 8`): the webcam scheduler is a thread in the app process; more workers would run it several times.
- All URLs in the pages are relative, so the app works under the sub-path `/umfrage/` (the absolute `/api/` belongs to the Data-Interface).
- Changing the image regions only affects new analyses (images are not stored). Fix the regions before the survey starts; the regions used for each value are stored in `metrics.rois_def`.
- Personal data (name, GPS location, time) is collected. Privacy policy: `backend/datenschutz.html` (served at `/umfrage/datenschutz`). It still contains **yellow placeholders** (contact e-mail, log retention) and shows a "draft" banner until they are filled in. Have it checked by the HTWG data protection officer (dsb@htwg-konstanz.de) before going public.
- Retention: a background thread anonymises votes older than 365 days (name, comment, GPS accuracy removed, coordinates rounded to ~1 km), as stated in the privacy policy (`RETENTION_DAYS` in `server.py`). Backups must follow the same rule.
- Votes require consent (checkbox); the server stores the accepted version in `votes.consent` (`CONSENT_VERSION` in `server.py`, bump it when the privacy policy changes).
- No third-party requests on page load: fonts are self-hosted (`backend/static/fonts`, SIL OFL), Windy players load only after a click.
