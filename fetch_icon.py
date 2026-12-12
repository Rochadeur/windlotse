"""Lädt ICON-D2 / ICON-EU Punktvorhersagen von opendata.dwd.de und schreibt JSON pro Spot.

Aufruf:  python fetch_icon.py [--model icon-d2|icon-eu|all] [--out web/data]
Benötigt: pip install eccodes numpy requests
"""
import argparse
import datetime as dt
import json
import math
import pathlib
import sys
from concurrent.futures import ThreadPoolExecutor

import eccodes
import numpy as np
import requests

# Seit Anfang Dezember 2026 liefert der DWD ICON nur noch in der neuen Ablage
# /weather/nwp/v1/m/<modell>/p/<PARAM>/r/<Lauf>/s/PT<hhh>H00M.grib2
# (unkomprimiert, ICON-Dreiecksgitter statt regulärem Lat/Lon-Gitter).
BASE = "https://opendata.dwd.de/weather/nwp/v1/m"
PARAMS = ["u_10m", "v_10m", "vmax_10m", "t_2m", "clct", "tot_prec"]
MS_TO_KN = 1.943844


def dwd_url(model, run, step, p):
    return f"{BASE}/{model}/p/{p.upper()}/r/{run:%Y-%m-%dT%H:%M}/s/PT{step:03d}H00M.grib2"


MODELS = {
    # D2: Läufe alle 3 h, 48 h Vorhersage, stündlich
    "icon-d2": {
        "runs": range(0, 24, 3),
        "steps": lambda run: range(0, 49),
    },
    # EU: 00/06/12/18 bis 120 h stündlich (Zwischenläufe reichen nur 51 h, daher nicht genutzt).
    # Bisherige Zeitachse beibehalten: bis 78 h stündlich, danach 3-stündlich.
    "icon-eu": {
        "runs": range(0, 24, 6),
        "steps": lambda run: list(range(0, 79)) + list(range(81, 121, 3)),
    },
}

session = requests.Session()


def latest_run(model):
    """Neuester Lauf, dessen letzte U_10M-Datei schon auf dem Server liegt."""
    cfg = MODELS[model]
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    for back in range(0, 30):
        run = now - dt.timedelta(hours=back)
        if run.hour not in cfg["runs"]:
            continue
        last = list(cfg["steps"](run))[-1]
        if session.head(dwd_url(model, run, last, "u_10m"), timeout=20).status_code == 200:
            return run
    raise RuntimeError(f"Kein vollständiger Lauf für {model} gefunden")


def load_values(url):
    r = session.get(url, timeout=120)
    r.raise_for_status()
    msg = eccodes.codes_new_from_message(r.content)
    try:
        return eccodes.codes_get_values(msg)
    finally:
        eccodes.codes_release(msg)


def grid_indices(model, run, spots):
    """Index der nächstgelegenen Gitterzelle je Spot (Koordinaten aus CLAT/CLON des Laufs)."""
    lat = load_values(dwd_url(model, run, 0, "clat"))
    lon = load_values(dwd_url(model, run, 0, "clon"))
    out = {}
    for s in spots:
        d2 = (lat - s["lat"]) ** 2 + ((lon - s["lon"]) * math.cos(math.radians(s["lat"]))) ** 2
        k = int(np.argmin(d2))
        if math.sqrt(d2[k]) * 111 > 10:
            raise ValueError(f"{s['name']} liegt außerhalb des Modellgebiets")
        out[s["id"]] = k
    return out


def fetch_field(url, idx):
    vals = load_values(url)
    return {sid: float(vals[k]) for sid, k in idx.items()}


def run_model(model, spots, out_dir):
    cfg = MODELS[model]
    run = latest_run(model)
    steps = list(cfg["steps"](run))
    print(f"{model}: Lauf {run:%Y-%m-%d %HZ}, {len(steps)} Zeitschritte", file=sys.stderr)

    idx = grid_indices(model, run, spots)
    jobs = [(p, st) for p in PARAMS for st in steps]
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda job: fetch_field(dwd_url(model, run, job[1], job[0]), idx), jobs))
    data = {(p, st): v for (p, st), v in zip(jobs, results)}

    for s in spots:
        sid = s["id"]
        rows = []
        prev_prec = 0.0
        for st in steps:
            u, v = data[("u_10m", st)][sid], data[("v_10m", st)][sid]
            prec = data[("tot_prec", st)][sid]
            rows.append({
                "t": (run + dt.timedelta(hours=st)).strftime("%Y-%m-%dT%H:%MZ"),
                "wind": round(math.hypot(u, v) * MS_TO_KN, 1),
                "gust": round(data[("vmax_10m", st)][sid] * MS_TO_KN, 1),
                # meteorologische Richtung: woher der Wind kommt
                "dir": round((math.degrees(math.atan2(-u, -v)) + 360) % 360),
                "temp": round(data[("t_2m", st)][sid] - 273.15, 1),
                "cloud": round(data[("clct", st)][sid]),
                "rain": round(max(prec - prev_prec, 0.0), 1),
            })
            prev_prec = prec
        path = out_dir / f"{sid}.{model}.json"
        path.write_text(json.dumps({
            "spot": s, "model": model, "run": run.strftime("%Y-%m-%dT%H:%MZ"),
            "fetched": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "rows": rows,
        }, ensure_ascii=False))
        print(f"  -> {path}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="all", choices=["all", *MODELS])
    ap.add_argument("--spots", default=pathlib.Path(__file__).with_name("spots.json"), type=pathlib.Path)
    ap.add_argument("--out", default=pathlib.Path(__file__).with_name("web") / "data", type=pathlib.Path)
    a = ap.parse_args()
    spots = json.loads(a.spots.read_text())
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "spots.json").write_text(json.dumps(spots, ensure_ascii=False))
    for m in (MODELS if a.model == "all" else [a.model]):
        run_model(m, spots, a.out)


if __name__ == "__main__":
    main()
