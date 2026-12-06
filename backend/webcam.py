"""FogCast – Webcam-Abruf und Bildanalyse.

Liefert pro Bild und pro Bildbereich (ROI) Kennzahlen, die mit Nebel zusammenhängen:

  mean        mittlere Helligkeit (0–255)
  std         RMS-Kontrast = Standardabweichung der Grauwerte
  contrast    robuster Kontrast (p95 - p5) / (p95 + p5), 0–1
  edges       mittlere Kantenstärke (Sobel); sinkt stark bei Nebel
  sharpness   Varianz des Laplace-Filters (Schärfe)
  dark        Dark-Channel-Mittel (0–1); steigt bei Dunst/Nebel (He et al. 2009)
  saturation  mittlere Farbsättigung (0–1); sinkt bei Nebel

Zusätzlich, wenn ROIs mit den Namen "fern" und "nah" existieren:
  edge_ratio  = edges(fern) / edges(nah)  -> Sichtweiten-Indikator, unabhängig
                von Belichtung; nahe 0 = Ferne verschwunden.

Die Grauwerte werden auf eine feste Breite skaliert, damit Bilder
unterschiedlicher Auflösung vergleichbar bleiben.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import numpy as np
import requests
from PIL import Image, ImageFilter

WINDY_URL = "https://api.windy.com/webcams/api/v3/webcams/{id}"
ANALYSIS_WIDTH = 640          # Bild wird vor der Analyse auf diese Breite skaliert
DARK_PATCH = 15               # Fenstergröße für den Dark Channel
KONSTANZ = (47.66, 9.17)


# ---------------------------------------------------------------- Abruf

class FetchError(Exception):
    pass


def windy_info(windy_id: str, api_key: str) -> dict:
    """Webcam-Metadaten inkl. Bild-URLs und Player-URLs von der Windy API v3."""
    r = requests.get(
        WINDY_URL.format(id=windy_id),
        params={"include": "images,player,location,urls"},
        headers={"x-windy-api-key": api_key},
        timeout=15,
    )
    if r.status_code != 200:
        raise FetchError(f"Windy API {r.status_code}: {r.text[:200]}")
    return r.json()


def _best_image_url(info: dict) -> str:
    cur = (info.get("images") or {}).get("current") or {}
    for key in ("full", "preview", "thumbnail", "icon"):   # größtes verfügbares zuerst
        if cur.get(key):
            return cur[key]
    raise FetchError("Keine Bild-URL in der Windy-Antwort")


def _parse_time(value) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def fetch_image(cam: dict, api_key: str | None) -> tuple[bytes, str | None, dict]:
    """Holt das aktuelle Bild einer Kamera.

    Rückgabe: (JPEG-Bytes, Aufnahmezeit laut Quelle oder None, Zusatzinfos)
    cam["source"]: "windy" (braucht windy_id + API-Key) oder "url" (direkte Bild-URL).
    """
    extra: dict = {}
    if cam.get("source") == "windy":
        if not api_key:
            raise FetchError("WINDY_API_KEY fehlt")
        info = windy_info(cam["windy_id"], api_key)
        url = _best_image_url(info)
        taken = _parse_time(info.get("lastUpdatedOn"))
        extra["player"] = info.get("player") or {}
        extra["title"] = info.get("title")
    elif cam.get("source") == "url":
        url, taken = cam["url"], None
    else:
        raise FetchError(f"Unbekannte Quelle: {cam.get('source')}")

    r = requests.get(url, timeout=20, headers={"User-Agent": "FogCast-HTWG/0.2"})
    if r.status_code != 200 or not r.headers.get("content-type", "image").startswith("image"):
        raise FetchError(f"Bild nicht abrufbar ({r.status_code})")
    if taken is None and r.headers.get("Last-Modified"):
        try:
            taken = parsedate_to_datetime(r.headers["Last-Modified"]).astimezone(timezone.utc).isoformat()
        except Exception:
            taken = None
    return r.content, taken, extra


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


# ---------------------------------------------------------------- Analyse

def _gray(rgb: np.ndarray) -> np.ndarray:
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def _sobel_mean(g: np.ndarray) -> float:
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    gx = (g[1:-1, 2:] - g[1:-1, :-2]) * 2 + (g[:-2, 2:] - g[:-2, :-2]) + (g[2:, 2:] - g[2:, :-2])
    gy = (g[2:, 1:-1] - g[:-2, 1:-1]) * 2 + (g[2:, :-2] - g[:-2, :-2]) + (g[2:, 2:] - g[:-2, 2:])
    return float(np.mean(np.hypot(gx, gy)) / 8)


def _laplace_var(g: np.ndarray) -> float:
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:] - 4 * g[1:-1, 1:-1]
    return float(lap.var())


def region_metrics(img: Image.Image) -> dict:
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    g = _gray(rgb)
    p5, p95 = np.percentile(g, [5, 95])
    mx, mn = rgb.max(axis=2), rgb.min(axis=2)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1), 0)
    dark_img = Image.fromarray(mn.astype(np.uint8)).filter(ImageFilter.MinFilter(DARK_PATCH))
    return {
        "mean": round(float(g.mean()), 2),
        "std": round(float(g.std()), 2),
        "contrast": round(float((p95 - p5) / max(p95 + p5, 1e-6)), 4),
        "edges": round(_sobel_mean(g), 3),
        "sharpness": round(_laplace_var(g), 2),
        "dark": round(float(np.asarray(dark_img).mean() / 255), 4),
        "saturation": round(float(sat.mean()), 4),
    }


def analyze(data: bytes, rois: list[dict]) -> dict:
    """Kennzahlen für das ganze Bild und jede ROI (x, y, w, h als Anteile 0–1)."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w0, h0 = img.size
    if w0 != ANALYSIS_WIDTH:
        img = img.resize((ANALYSIS_WIDTH, max(1, round(h0 * ANALYSIS_WIDTH / w0))), Image.BILINEAR)
    W, H = img.size
    out = {"size": [w0, h0], "gesamt": region_metrics(img), "rois": {}}
    for r in rois or []:
        box = (round(r["x"] * W), round(r["y"] * H),
               round((r["x"] + r["w"]) * W), round((r["y"] + r["h"]) * H))
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            continue
        out["rois"][r["name"]] = region_metrics(img.crop(box))
    f, n = out["rois"].get("fern"), out["rois"].get("nah")
    if f and n and n["edges"] > 0:
        out["edge_ratio"] = round(f["edges"] / n["edges"], 4)
    return out


# ---------------------------------------------------------------- Sonnenstand

def sun_elevation(when: datetime, lat: float = KONSTANZ[0], lon: float = KONSTANZ[1]) -> float:
    """Sonnenhöhe in Grad (NOAA-Näherung, ±0.5°). Nachtbilder lassen sich damit filtern."""
    when = when.astimezone(timezone.utc)
    doy = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60 + when.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    tst = hour * 60 + eqt + 4 * lon
    ha = math.radians(tst / 4 - 180)
    la = math.radians(lat)
    cos_z = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return round(90 - math.degrees(math.acos(max(-1, min(1, cos_z)))), 2)


if __name__ == "__main__":     # schneller Test: python webcam.py bild.jpg
    import json, sys
    rois = [{"name": "fern", "x": 0, "y": .3, "w": 1, "h": .2}, {"name": "nah", "x": 0, "y": .7, "w": 1, "h": .3}]
    print(json.dumps(analyze(open(sys.argv[1], "rb").read(), rois), indent=2))
    print("Sonnenhöhe jetzt:", sun_elevation(datetime.now(timezone.utc)))
