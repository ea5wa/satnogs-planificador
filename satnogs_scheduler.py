#!/usr/bin/env python3
"""
Programador automático de observaciones SatNOGS.

Lee una lista de satélites (satelites.yaml), calcula sus pases sobre la estación,
elige el transmisor adecuado para la antena, evita solapes con las observaciones
ya programadas y las encarga en SatNOGS Network.

Uso:
    python satnogs_scheduler.py                 # simulación: solo muestra lo que haría
    python satnogs_scheduler.py --schedule      # programa de verdad (necesita token)

Estación: --station, variable SATNOGS_STATION_ID o station_id en satelites.yaml.
Token: variable de entorno SATNOGS_API_TOKEN (Network -> tu perfil -> API Key).
"""
import argparse
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests
import yaml
from skyfield.api import EarthSatellite, load, wgs84

NETWORK = "https://network.satnogs.org/api"
DB = "https://db.satnogs.org/api"
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php?CATNR={}&FORMAT=TLE"
UA = {"User-Agent": "satnogs-auto-scheduler-script/1.0"}

# SatNOGS Network rechaza observaciones de menos de 180 s
MIN_DURATION_S = 180

for _out in (sys.stdout, sys.stderr):
    if _out and hasattr(_out, "reconfigure"):
        _out.reconfigure(encoding="utf-8")
ts = load.timescale()


@dataclass
class Pass:
    norad: int
    name: str
    priority: int
    start: datetime
    end: datetime
    max_el: float
    transmitter: dict


def http_get(url, params=None, tries=3):
    """GET con reintentos: los servidores de SatNOGS a veces tardan en responder."""
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=60)
            if r.status_code >= 500 and attempt < tries - 1:
                raise requests.ConnectionError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r
        except (requests.Timeout, requests.ConnectionError):
            if attempt == tries - 1:
                raise
            time.sleep(5 * (attempt + 1))


def get_json(url, **params):
    return http_get(url, params).json()


def get_all_pages(url, **params):
    """Sigue la paginación de la API (lista o {'results', 'next'})."""
    out = []
    while url:
        r = http_get(url, params)
        data = r.json()
        if isinstance(data, list):
            out.extend(data)
            url = r.links.get("next", {}).get("url")
        else:
            out.extend(data.get("results", []))
            url = data.get("next")
        params = None
    return out


def get_tle(norad):
    try:
        data = get_json(f"{DB}/tle/", norad_cat_id=norad)
        if data:
            t = data[0]
            return t["tle0"].removeprefix("0 ").strip(), t["tle1"], t["tle2"]
    except requests.RequestException:
        pass
    r = requests.get(CELESTRAK.format(norad), headers=UA, timeout=30)
    lines = [l.strip() for l in r.text.strip().splitlines()]
    if len(lines) >= 3 and lines[1].startswith("1 "):
        return lines[0], lines[1], lines[2]
    return None


def in_antenna_range(freq, antennas):
    return bool(freq) and any(a["frequency"] <= freq <= a["frequency_max"] for a in antennas)


VOICE_MODES = ("CW", "FM", "USB", "LSB")


def is_usable(t, antennas):
    return bool(t.get("alive") and t.get("status") == "active"
            and in_antenna_range(t.get("downlink_low"), antennas))


def pick_transmitter(sat_cfg, antennas):
    """Elige UN transmisor por satélite (SatNOGS solo graba uno por observación).

    1. Solo transmisores vivos, activos y dentro de la banda de la antena.
    2. Si se indica `transmitter` (UUID o lista de UUIDs), se usa el primero
       de la lista que sea utilizable (orden = preferencia).
    3. Si se indica `mode` (texto o lista), se filtra por modo, en ese orden.
    4. Si no, se prefieren modos de datos frente a CW / voz.
    """
    txs = get_json(f"{DB}/transmitters/", satellite__norad_cat_id=sat_cfg["norad"])
    usable = [t for t in txs if is_usable(t, antennas)]

    wanted = sat_cfg.get("transmitter")
    if wanted:
        wanted = [wanted] if isinstance(wanted, str) else wanted
        by_uuid = {t["uuid"]: t for t in usable}
        for uuid in wanted:
            if uuid in by_uuid:
                return by_uuid[uuid]
        return None

    modes = sat_cfg.get("mode")
    if modes:
        modes = [modes] if isinstance(modes, str) else modes
        for m in modes:
            for t in usable:
                if (t.get("mode") or "").upper() == m.upper():
                    return t
        return None

    usable.sort(key=lambda t: (t.get("mode") or "").upper() in VOICE_MODES)
    return usable[0] if usable else None


def list_transmitters(norad, antennas):
    txs = get_json(f"{DB}/transmitters/", satellite__norad_cat_id=norad)
    if not txs:
        print(f"No hay transmisores para {norad} en SatNOGS DB (¿ID de SatNOGS distinto al NORAD?).")
        return
    print(f"\nTransmisores de {norad}  (✔ = utilizable con tu antena)\n")
    print(f"  {'':2}{'UUID':<24}{'MHz':>10}  {'Modo':<8}{'Estado':<10}Descripción")
    for t in sorted(txs, key=lambda t: t.get("downlink_low") or 0):
        f = t.get("downlink_low")
        ok = "✔" if is_usable(t, antennas) else " "
        status = t.get("status") if t.get("alive") else "muerto"
        print(f"  {ok} {t['uuid']:<24}{(f or 0)/1e6:>10.3f}  {(t.get('mode') or '-'):<8}{status:<10}{t['description']}")


def compute_passes(sat_cfg, tle, tx, station, t0, t1, min_el):
    name, l1, l2 = tle
    sat = EarthSatellite(l1, l2, name, ts)
    obs = wgs84.latlon(station["lat"], station["lng"], elevation_m=station["altitude"])
    times, events = sat.find_events(obs, ts.from_datetime(t0), ts.from_datetime(t1),
                                    altitude_degrees=station["min_horizon"])
    passes, rise, peak = [], None, 0.0
    for t, ev in zip(times, events):
        if ev == 0:
            rise, peak = t, 0.0
        elif ev == 1 and rise is not None:
            alt, _, _ = (sat - obs).at(t).altaz()
            peak = max(peak, alt.degrees)
        elif ev == 2 and rise is not None:
            if peak >= min_el and (t.utc_datetime() - rise.utc_datetime()).total_seconds() >= MIN_DURATION_S:
                passes.append(Pass(sat_cfg["norad"], sat_cfg.get("name", name),
                                   int(sat_cfg.get("priority", 1)),
                                   rise.utc_datetime(), t.utc_datetime(), peak, tx))
            rise = None
    return passes


def overlaps(a_start, a_end, b_start, b_end, gap):
    return a_start < b_end + gap and b_start < a_end + gap


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "satelites.yaml"))
    ap.add_argument("--schedule", action="store_true", help="enviar las observaciones a SatNOGS Network")
    ap.add_argument("--hours", type=float, help="sobrescribe horizon_hours")
    ap.add_argument("--transmisores", type=int, metavar="NORAD",
                    help="lista los transmisores de un satélite y termina")
    ap.add_argument("--station", type=int, help="número de tu estación en SatNOGS Network")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    station_id = args.station or os.environ.get("SATNOGS_STATION_ID") or cfg.get("station_id")
    if not station_id:
        sys.exit("Falta la estación: usa --station NÚMERO, la variable SATNOGS_STATION_ID "
                 "o station_id en satelites.yaml.")
    station_id = int(station_id)
    station = get_json(f"{NETWORK}/stations/{station_id}/")
    antennas = station["antenna"]
    print(f"Estación {station_id} '{station['name']}' - estado: {station['status']}")
    print("Antenas: " + ", ".join(f"{a['band']} {a['frequency']/1e6:.0f}-{a['frequency_max']/1e6:.0f} MHz" for a in antennas))
    if args.transmisores:
        list_transmitters(args.transmisores, antennas)
        return
    if station["status"] == "Offline":
        sys.exit("La estación está Offline: no se puede programar.")

    now = datetime.now(timezone.utc)
    t0 = now + timedelta(minutes=cfg.get("start_delay_minutes", 10))
    t1 = now + timedelta(hours=args.hours or cfg.get("horizon_hours", 24))
    gap = timedelta(minutes=cfg.get("gap_minutes", 1))
    default_min_el = cfg.get("min_elevation", station.get("min_culmination", 10))

    # Observaciones ya programadas en la estación
    busy = [(parse_dt(j["start"]), parse_dt(j["end"]))
            for j in get_all_pages(f"{NETWORK}/jobs/", ground_station=station_id)]
    print(f"Observaciones futuras ya programadas: {len(busy)}\n")

    candidates = []
    for sc in cfg["satellites"]:
        label = f"{sc.get('name', '')} ({sc['norad']})"
        tx = pick_transmitter(sc, antennas)
        if not tx:
            print(f"  - {label}: sin transmisor activo compatible con la antena, se omite")
            continue
        tle = get_tle(sc["norad"])
        if not tle:
            print(f"  - {label}: sin TLE disponible, se omite")
            continue
        ps = compute_passes(sc, tle, tx, station, t0, t1, sc.get("min_elevation", default_min_el))
        print(f"  - {label}: {len(ps)} pases útiles, transmisor '{tx['description']}' "
              f"{tx['downlink_low']/1e6:.3f} MHz {tx.get('mode')}")
        candidates.extend(ps)

    # Prioridad mayor primero, luego mayor elevación
    candidates.sort(key=lambda p: (-p.priority, -p.max_el))
    chosen = []
    for p in candidates:
        if any(overlaps(p.start, p.end, s, e, gap) for s, e in busy):
            continue
        busy.append((p.start, p.end))
        chosen.append(p)
    chosen.sort(key=lambda p: p.start)

    print(f"\nObservaciones a programar: {len(chosen)}")
    for p in chosen:
        print(f"  {p.start:%Y-%m-%d %H:%M:%S} -> {p.end:%H:%M:%S} UTC  "
              f"{p.name:<15} el.máx {p.max_el:5.1f}°  {p.transmitter['uuid']}")

    if not chosen:
        return
    if not args.schedule:
        print("\nModo simulación. Usa --schedule para programarlas de verdad.")
        return

    token = os.environ.get("SATNOGS_API_TOKEN") or cfg.get("api_token")
    if not token:
        sys.exit("Falta el token: define la variable de entorno SATNOGS_API_TOKEN.")

    payload = [{
        "ground_station": station_id,
        "transmitter_uuid": p.transmitter["uuid"],
        "start": p.start.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "end": p.end.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
    } for p in chosen]
    r = requests.post(f"{NETWORK}/observations/", json=payload,
                      headers={**UA, "Authorization": f"Token {token}"}, timeout=60)
    if r.ok:
        print(f"\nProgramadas {len(payload)} observaciones correctamente.")
    else:
        sys.exit(f"\nError {r.status_code} al programar: {r.text}")


if __name__ == "__main__":
    main()
