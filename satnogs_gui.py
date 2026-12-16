#!/usr/bin/env python3
"""
SatNOGS Planificador - interfaz gráfica para Windows.

La primera vez pide el número de estación y la API Key de SatNOGS Network.

1. Busca un satélite en la lista (SatNOGS DB).
2. Elige uno de sus transmisores y pulsa "Añadir al buffer" (o doble clic).
3. Con "Calcular pases" ves qué observaciones se programarían.
4. Con "Encargar todas" se envían a SatNOGS Network para tu estación.

Modo automático (sin ventana, para el Programador de tareas de Windows):
    SatNOGS-Planificador.exe --auto
Programa las observaciones del buffer guardado y deja el resultado en registro.log.
"""
import json
import os
import queue
import sys
import threading
import traceback
import webbrowser
from datetime import datetime, timedelta, timezone
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import requests

import satnogs_scheduler as core

APP_NAME = "SatNOGS Planificador"
BASE_DIR = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
# Los datos se guardan siempre en %APPDATA%\SatNOGS-Planificador, da igual dónde esté el .exe
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "SatNOGS-Planificador")
LISTS_DIR = os.path.join(DATA_DIR, "listas")
SETTINGS_FILE = os.path.join(DATA_DIR, "ajustes.json")
BUFFER_FILE = os.path.join(DATA_DIR, "buffer.json")
LOG_FILE = os.path.join(DATA_DIR, "registro.log")

# SatNOGS Network no acepta observaciones a más de 48 h vista.
MAX_HOURS = 48
SAFETY_MINUTES = 15   # margen para que no caduquen entre el cálculo y el envío

DEFAULT_SETTINGS = {
    "station_id": None,   # se pide en el primer arranque
    "token": "",
    "horizon_hours": 48,
    "min_elevation": 15,
    "start_delay_minutes": 10,
    "gap_minutes": 1,
    "allow_violators": False,
}


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def fmt_freq(hz):
    return f"{hz / 1e6:.3f}" if hz else "-"


def init_data_dir():
    os.makedirs(LISTS_DIR, exist_ok=True)
    # Migrar archivos de versiones anteriores que estaban junto al .exe
    for name in ("ajustes.json", "buffer.json"):
        old, new = os.path.join(BASE_DIR, name), os.path.join(DATA_DIR, name)
        if os.path.exists(old) and not os.path.exists(new):
            os.replace(old, new)


def log(text):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")
    except OSError:
        pass


def api_error(r):
    """Convierte la respuesta de error de SatNOGS en texto legible."""
    try:
        data = r.json()
    except ValueError:
        return f"HTTP {r.status_code}: {r.text[:500]}"

    def flat(x):
        if isinstance(x, dict):
            return "; ".join(f"{k}: {flat(v)}" if k != "non_field_errors" else flat(v) for k, v in x.items())
        if isinstance(x, list):
            return "; ".join(flat(v) for v in x if v)
        return str(x)
    return f"HTTP {r.status_code}: {flat(data)}"


def is_configured(s):
    return bool(s.get("station_id") and s.get("token"))


def check_access(station_id, token):
    """Comprueba estación y API Key con una lectura (no programa nada). Devuelve (estación, error)."""
    try:
        r = requests.get(f"{core.NETWORK}/stations/{station_id}/", timeout=60,
                         headers={**core.UA, "Authorization": f"Token {token}"})
    except requests.RequestException:
        return None, "No se puede conectar con SatNOGS Network. Comprueba tu conexión o inténtalo más tarde."
    if r.status_code == 401:
        return None, "SatNOGS no reconoce esa API Key. Revisa que la hayas copiado entera."
    if r.status_code == 404:
        return None, f"No existe la estación {station_id} en SatNOGS Network."
    if not r.ok:
        return None, f"SatNOGS no ha podido responder. {api_error(r)}"
    try:
        return r.json(), None
    except ValueError:
        return None, "SatNOGS ha devuelto una respuesta inesperada. ¿Está en mantenimiento?"


def violation_info(status=lambda t: None):
    """Devuelve ({uuid: transmisor}, {sat_id de satélites infractores})."""
    status("Comprobando transmisores en SatNOGS DB…")
    txs = {t["uuid"]: t for t in core.get_json(f"{core.DB}/transmitters/")}
    sats = {x["sat_id"] for x in core.get_json(f"{core.DB}/satellites/") if x.get("is_frequency_violator")}
    return txs, sats


def is_violator(t, violator_sats):
    return bool(t.get("frequency_violation")) or t.get("sat_id") in violator_sats


OBS_CACHE_FILE = os.path.join(DATA_DIR, "observaciones_cache.json")


class RateLimited(Exception):
    pass


def station_transmitters(station_id, days, token="", status=lambda t: None):
    """Transmisores usados en las observaciones de la estación en los últimos `days` días.

    Las observaciones se guardan en una caché local: solo se descargan las nuevas
    (más los 3 últimos días, cuyo estado puede haber cambiado). SatNOGS limita mucho
    las consultas a /observations/ por hora.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    cache = load_json(OBS_CACHE_FILE, {})
    if cache.get("station_id") != station_id:
        cache = {"station_id": station_id, "oldest": None, "obs": {}}
    obs = cache["obs"]

    oldest = core.parse_dt(cache["oldest"]) if cache.get("oldest") else None
    newest = max((core.parse_dt(o["start"]) for o in obs.values()), default=None)
    if oldest and newest and oldest <= since:
        fetch_from = max(since, min(newest, now) - timedelta(days=3))   # actualización incremental
    else:
        fetch_from = since                                              # descarga completa del periodo

    headers = dict(core.UA)
    if token:
        headers["Authorization"] = f"Token {token}"
    url = f"{core.NETWORK}/observations/"
    params = {"ground_station": station_id, "start": fetch_from.strftime("%Y-%m-%dT%H:%M:%SZ")}
    page, warning = 0, None
    try:
        while url:
            page += 1
            status(f"Consultando observaciones de la estación {station_id} (página {page})…")
            r = requests.get(url, params=params, headers=headers, timeout=60)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "0") or 0)
                raise RateLimited(f"SatNOGS limita las consultas: hay que esperar unos {max(1, wait // 60)} minutos.")
            r.raise_for_status()
            for o in r.json():
                if o.get("transmitter_uuid"):
                    obs[str(o["id"])] = {k: o.get(k) for k in (
                        "start", "status", "sat_id", "norad_cat_id", "tle0", "transmitter_uuid",
                        "transmitter_description", "transmitter_mode", "transmitter_downlink_low")}
            url, params = r.links.get("next", {}).get("url"), None
        if not oldest or fetch_from < oldest:
            cache["oldest"] = fetch_from.isoformat()
    except RateLimited as exc:
        if not obs:
            raise
        warning = f"{exc} Se muestran los datos guardados."
    finally:
        # Guardar lo descargado aunque se corte a medias (sin marcar el periodo como completo)
        cutoff = now - timedelta(days=365)
        cache["obs"] = {k: v for k, v in obs.items() if core.parse_dt(v["start"]) >= cutoff}
        save_json(OBS_CACHE_FILE, cache)

    stats = {}
    for o in obs.values():
        if core.parse_dt(o["start"]) < since:
            continue
        uuid = o["transmitter_uuid"]
        e = stats.setdefault(uuid, {"uuid": uuid, "sat_id": o.get("sat_id"), "norad": o.get("norad_cat_id"),
                                    "tle_name": (o.get("tle0") or "").removeprefix("0 ").strip(),
                                    "desc": o.get("transmitter_description") or "",
                                    "mode": o.get("transmitter_mode"),
                                    "freq": o.get("transmitter_downlink_low"),
                                    "count": 0, "good": 0, "done": 0, "last": ""})
        e["count"] += 1
        if o.get("status") in ("good", "bad", "failed"):
            e["done"] += 1
            e["good"] += o["status"] == "good"
        e["last"] = max(e["last"], o.get("start") or "")
    return sorted(stats.values(), key=lambda e: -e["count"]), warning


def compute_plan(s, buffer, status=lambda t: None):
    """Calcula los pases del buffer que caben en la estación sin solaparse."""
    station = core.get_json(f"{core.NETWORK}/stations/{s['station_id']}/")
    now = datetime.now(timezone.utc)
    hours = min(s["horizon_hours"], MAX_HOURS)
    t0 = now + timedelta(minutes=s["start_delay_minutes"])
    t1 = now + timedelta(hours=hours) - timedelta(minutes=SAFETY_MINUTES)
    gap = timedelta(minutes=s["gap_minutes"])

    status("Consultando observaciones ya programadas…")
    jobs = core.get_all_pages(f"{core.NETWORK}/jobs/", ground_station=s["station_id"])
    busy = [(core.parse_dt(j["start"]), core.parse_dt(j["end"])) for j in jobs]
    n_existing = len(busy)
    # Observaciones ya programadas de los transmisores del buffer (para mostrarlas)
    names = {b["uuid"]: b["name"] for b in buffer}
    already = [core.Pass(j.get("norad_cat_id"), names[j["transmitter"]], 0, core.parse_dt(j["start"]),
                         core.parse_dt(j["end"]), j.get("max_altitude") or 0,
                         {"uuid": j["transmitter"], "description": "", "mode": j.get("mode")})
               for j in jobs if j.get("transmitter") in names]

    all_tx, violator_sats = violation_info(status)
    candidates, tle_cache, skipped = [], {}, []
    for b in buffer:
        t = all_tx.get(b["uuid"])
        if t is None or not t.get("alive") or t.get("status") != "active":
            skipped.append(f"{b['name']} (transmisor inactivo)")
            continue
        if is_violator(t, violator_sats) and not s.get("allow_violators"):
            skipped.append(f"{b['name']} (infractor de frecuencia)")
            continue
        status(f"Calculando pases de {b['name']}…")
        if b["norad"] not in tle_cache:
            tle_cache[b["norad"]] = core.get_tle(b["norad"])
        tle = tle_cache[b["norad"]]
        if not tle:
            continue
        tx = {"uuid": b["uuid"], "description": b["desc"], "downlink_low": b["freq"], "mode": b["mode"]}
        min_el = b["min_elevation"] if b["min_elevation"] is not None else s["min_elevation"]
        candidates += core.compute_passes({"norad": b["norad"], "name": b["name"], "priority": b["priority"]},
                                          tle, tx, station, t0, t1, min_el)

    candidates.sort(key=lambda p: (-p.priority, -p.max_el))
    chosen = []
    for p in candidates:
        if any(core.overlaps(p.start, p.end, a, e, gap) for a, e in busy):
            continue
        busy.append((p.start, p.end))
        chosen.append(p)
    chosen.sort(key=lambda p: p.start)
    missing = [n for n, t in tle_cache.items() if not t]
    return chosen, n_existing, len(candidates), missing, skipped, already


def send_plan(s, plan, status=lambda t: None):
    """Envía las observaciones. Devuelve {índice: 'programada' | 'error …'}."""
    def payload(p):
        return {"ground_station": s["station_id"], "transmitter_uuid": p.transmitter["uuid"],
                "start": p.start.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                "end": p.end.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]}

    def post(data):
        return requests.post(f"{core.NETWORK}/observations/", json=data, timeout=60,
                             headers={**core.UA, "Authorization": f"Token {s['token']}"})

    r = post([payload(p) for p in plan])
    if r.ok:
        states = {i: "programada" for i in range(len(plan))}
    elif r.status_code in (401, 403):
        raise RuntimeError(f"SatNOGS rechazó la API Key. {api_error(r)}")
    else:
        # Si falla el lote, se envían una a una para saber cuál falla
        states = {}
        for i, p in enumerate(plan):
            status(f"Enviando {i + 1}/{len(plan)}…")
            ri = post([payload(p)])
            states[i] = "programada" if ri.ok else f"error · {api_error(ri)}"
    for i, p in enumerate(plan):
        log(f"{p.start:%Y-%m-%d %H:%M} UTC  {p.name:<16} {p.transmitter.get('mode') or '-':<6} {states[i]}")
    return states


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1280, int(sw * .92))}x{min(820, int(sh * .85))}+20+20")
        self.minsize(1000, 650)

        init_data_dir()
        self.settings = {**DEFAULT_SETTINGS, **load_json(SETTINGS_FILE, {})}
        if not self.settings["token"]:
            self.settings["token"] = os.environ.get("SATNOGS_API_TOKEN", "")
        self.buffer = load_json(BUFFER_FILE, [])

        self.station = None
        self.violator_sats = set()
        self.sats = []          # satélites en órbita
        self.tx_by_sat = {}     # sat_id -> [transmisores]
        self.plan = []          # pases calculados
        self.already = []       # del buffer, ya programadas
        self.busy = False
        self.q = queue.Queue()

        self._build_ui()
        self._refresh_buffer()
        self.after(100, self._poll_queue)
        if is_configured(self.settings):
            self.load_data()
        else:
            self.v_status.set("Falta configurar la estación y la API Key")
            self.after(200, self.setup_dialog)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Treeview", rowheight=22)
        style.configure("Big.TButton", font=("Segoe UI", 10, "bold"), padding=6)

        # --- Ajustes
        top = ttk.LabelFrame(self, text="Estación y ajustes", padding=6)
        top.pack(fill="x", padx=8, pady=(8, 4))
        self.v_station = tk.StringVar(value=str(self.settings["station_id"] or ""))
        self.v_token = tk.StringVar(value=self.settings["token"])
        self.v_hours = tk.StringVar(value=str(self.settings["horizon_hours"]))
        self.v_minel = tk.StringVar(value=str(self.settings["min_elevation"]))
        self.v_delay = tk.StringVar(value=str(self.settings["start_delay_minutes"]))
        fields = [("Estación", self.v_station, 6), ("Horas a planificar", self.v_hours, 5),
                  ("Elev. mín. (°)", self.v_minel, 5), ("Empezar en (min)", self.v_delay, 5)]
        col = 0
        for label, var, w in fields:
            ttk.Label(top, text=label).grid(row=0, column=col, padx=(6, 2))
            ttk.Entry(top, textvariable=var, width=w).grid(row=0, column=col + 1, padx=(0, 8))
            col += 2
        ttk.Label(top, text="API Key").grid(row=0, column=col, padx=(6, 2))
        self.e_token = ttk.Entry(top, textvariable=self.v_token, width=44, show="•")
        self.e_token.grid(row=0, column=col + 1)
        self.v_show = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="ver", variable=self.v_show,
                        command=lambda: self.e_token.config(show="" if self.v_show.get() else "•")
                        ).grid(row=0, column=col + 2, padx=4)
        self.v_viol = tk.BooleanVar(value=bool(self.settings.get("allow_violators")))
        ttk.Checkbutton(top, text="Permitir infractores de frecuencia ⚠", variable=self.v_viol
                        ).grid(row=2, column=0, columnspan=6, sticky="w", padx=6, pady=(4, 0))
        ttk.Button(top, text="Guardar ajustes", command=self.save_settings).grid(row=0, column=col + 3, padx=6)
        ttk.Button(top, text="Recargar datos", command=self.load_data).grid(row=0, column=col + 4, padx=2)
        self.l_station = ttk.Label(top, text="", foreground="#555")
        self.l_station.grid(row=1, column=0, columnspan=col + 5, sticky="w", padx=6, pady=(4, 0))

        # --- Zona central: satélites | transmisores
        paned = ttk.PanedWindow(self, orient="vertical")
        paned.pack(fill="both", expand=True, padx=8, pady=4)

        upper = ttk.PanedWindow(paned, orient="horizontal")
        paned.add(upper, weight=3)

        # Satélites
        f_sat = ttk.LabelFrame(upper, text="Satélites", padding=4)
        upper.add(f_sat, weight=2)
        sf = ttk.Frame(f_sat)
        sf.pack(fill="x")
        ttk.Label(sf, text="Buscar:").pack(side="left")
        self.v_search = tk.StringVar()
        self.v_search.trace_add("write", lambda *_: self._refresh_sats())
        ttk.Entry(sf, textvariable=self.v_search).pack(side="left", fill="x", expand=True, padx=4)
        self.v_compat = tk.BooleanVar(value=True)
        ttk.Checkbutton(sf, text="Solo compatibles con mi antena", variable=self.v_compat,
                        command=self._refresh_sats).pack(side="left")
        self.t_sat = self._tree(f_sat, [("name", "Nombre", 200), ("norad", "ID", 70),
                                        ("names", "Otros nombres", 160), ("ntx", "Tx útiles", 70)])
        self.t_sat.bind("<<TreeviewSelect>>", lambda e: self._refresh_tx())

        # Transmisores
        f_tx = ttk.LabelFrame(upper, text="Transmisores del satélite seleccionado", padding=4)
        upper.add(f_tx, weight=3)
        self.t_tx = self._tree(f_tx, [("ok", "", 26), ("freq", "MHz", 80), ("mode", "Modo", 70),
                                      ("baud", "Baud", 60), ("status", "Estado", 70),
                                      ("desc", "Descripción", 280)])
        self.t_tx.tag_configure("bad", foreground="#999")
        self.t_tx.tag_configure("viol", foreground="#b35c00")
        self.t_tx.bind("<Double-1>", lambda e: self.add_to_buffer())
        bt = ttk.Frame(f_tx)
        bt.pack(fill="x", pady=(4, 0))
        ttk.Label(bt, text="✔ = utilizable con tu antena · ⚠ = infractor de frecuencia · doble clic para añadir",
                  foreground="#555").pack(side="left")
        ttk.Button(bt, text="Añadir al buffer  ↓", style="Big.TButton",
                   command=self.add_to_buffer).pack(side="right")

        # --- Zona inferior: buffer | plan
        lower = ttk.PanedWindow(paned, orient="horizontal")
        paned.add(lower, weight=2)

        f_buf = ttk.LabelFrame(lower, text="Buffer: satélites/transmisores a observar", padding=4)
        lower.add(f_buf, weight=1)
        self.t_buf = self._tree(f_buf, [("prio", "Prio", 40), ("name", "Satélite", 130), ("norad", "ID", 60),
                                        ("freq", "MHz", 75), ("mode", "Modo", 60),
                                        ("minel", "Elev.", 45), ("desc", "Transmisor", 180)])
        bb = ttk.Frame(f_buf)
        bb.pack(fill="x", pady=(4, 0))
        ttk.Button(bb, text="Prioridad +", command=lambda: self.change_prio(+1)).pack(side="left")
        ttk.Button(bb, text="Prioridad −", command=lambda: self.change_prio(-1)).pack(side="left", padx=4)
        ttk.Button(bb, text="Elevación…", command=self.change_minel).pack(side="left")
        ttk.Button(bb, text="Quitar", command=self.remove_from_buffer).pack(side="left", padx=4)
        ttk.Button(bb, text="Vaciar", command=self.clear_buffer).pack(side="left")
        ttk.Button(bb, text="Usados en mi estación…", command=self.station_history_dialog
                   ).pack(side="left", padx=4)
        ttk.Button(bb, text="Abrir lista…", command=self.open_list).pack(side="right")
        ttk.Button(bb, text="Guardar lista…", command=self.save_list).pack(side="right", padx=4)

        f_plan = ttk.LabelFrame(lower, text="Observaciones calculadas (hora UTC)", padding=4)
        lower.add(f_plan, weight=1)
        self.t_plan = self._tree(f_plan, [("start", "Inicio", 130), ("end", "Fin", 65), ("name", "Satélite", 120),
                                          ("el", "El. máx", 55), ("mode", "Modo", 60), ("state", "Estado", 110)])
        self.t_plan.tag_configure("ok", foreground="#08702a")
        self.t_plan.tag_configure("err", foreground="#b00020")
        self.t_plan.bind("<Double-1>", self._plan_detail)
        self.t_plan.tag_configure("old", foreground="#999")
        pb = ttk.Frame(f_plan)
        pb.pack(fill="x", pady=(4, 0))
        ttk.Button(pb, text="Calcular pases", command=self.calculate).pack(side="left")
        self.show_already = tk.BooleanVar(value=True)
        ttk.Checkbutton(pb, text="Ver ya programadas", variable=self.show_already,
                        command=lambda: self._show_plan(getattr(self, "plan_states", None))).pack(side="left", padx=8)
        self.b_schedule = ttk.Button(pb, text="Encargar todas las observaciones", style="Big.TButton",
                                     command=self.schedule_all)
        self.b_schedule.pack(side="right")

        # --- Barra de estado
        self.v_status = tk.StringVar(value="Listo")
        sb = ttk.Frame(self)
        sb.pack(fill="x", side="bottom")
        self.progress = ttk.Progressbar(sb, mode="indeterminate", length=160)
        self.progress.pack(side="right", padx=8, pady=4)
        ttk.Label(sb, textvariable=self.v_status, anchor="w").pack(side="left", fill="x", padx=8, pady=4)

    def _tree(self, parent, cols):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=(4, 0))
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        for key, title, width in cols:
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=20, stretch=key in ("desc", "name", "names"))
        ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        return tree

    # ----------------------------------------------------------- tareas en 2º plano
    def run_bg(self, label, work, done):
        if self.busy:
            messagebox.showinfo(APP_NAME, "Espera a que termine la operación en curso.")
            return
        self.busy = True
        self.v_status.set(label)
        self.progress.start(12)

        def runner():
            try:
                self.q.put((done, work(), None))
            except Exception as exc:  # noqa: BLE001
                self.q.put((done, None, exc))

        threading.Thread(target=runner, daemon=True).start()

    def _poll_queue(self):
        try:
            while True:
                item = self.q.get_nowait()
                if item[0] == "status":
                    self.v_status.set(item[1])
                    continue
                done, result, exc = item
                self.busy = False
                self.progress.stop()
                if exc:
                    self.v_status.set(f"Error: {exc}")
                    if sys.stderr:
                        traceback.print_exception(exc)
                    messagebox.showerror(APP_NAME, f"Error:\n{exc}")
                else:
                    done(result)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def bg_status(self, text):
        self.q.put(("status", text))

    # ------------------------------------------------------- primer arranque
    def setup_dialog(self):
        """Pide la estación y la API Key. Sin ellas no se puede usar el programa."""
        win = tk.Toplevel(self)
        win.title("Configuración inicial")
        win.resizable(False, False)
        win.transient(self)
        f = ttk.Frame(win, padding=16)
        f.pack()
        ttk.Label(f, text="Configura tu estación SatNOGS", font=("Segoe UI", 12, "bold")
                  ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="Solo se pide la primera vez. Después puedes cambiarlo en la ventana principal.",
                  foreground="#555").grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 12))

        v_station = tk.StringVar(value=self.v_station.get())
        v_token = tk.StringVar(value=self.v_token.get())
        v_show = tk.BooleanVar(value=False)
        v_msg = tk.StringVar()
        ttk.Label(f, text="Número de estación").grid(row=2, column=0, sticky="w", padx=(0, 10))
        e_station = ttk.Entry(f, textvariable=v_station, width=10)
        e_station.grid(row=2, column=1, sticky="w")
        ttk.Label(f, text="El número que aparece en la dirección de tu estación: "
                          "network.satnogs.org/stations/NÚMERO", foreground="#555"
                  ).grid(row=3, column=1, sticky="w", pady=(0, 10))
        ttk.Label(f, text="API Key").grid(row=4, column=0, sticky="w", padx=(0, 10))
        e_token = ttk.Entry(f, textvariable=v_token, width=50, show="•")
        e_token.grid(row=4, column=1, sticky="w")
        ttk.Checkbutton(f, text="ver", variable=v_show,
                        command=lambda: e_token.config(show="" if v_show.get() else "•")
                        ).grid(row=5, column=1, sticky="w")
        ttk.Label(f, text="La encuentras en tu perfil de SatNOGS Network. Se guarda sin cifrar en este PC,\n"
                          "en tu carpeta de usuario, y solo se envía a SatNOGS Network.", foreground="#555"
                  ).grid(row=6, column=1, sticky="w")
        ttk.Label(f, textvariable=v_msg, foreground="#b00020", wraplength=480
                  ).grid(row=7, column=0, columnspan=2, sticky="w", pady=10)
        bts = ttk.Frame(f)
        bts.grid(row=8, column=0, columnspan=2, sticky="ew")

        def accept(*_):
            if self.busy:
                return
            token = v_token.get().strip()
            try:
                sid = int(v_station.get())
            except ValueError:
                sid = 0
            if sid <= 0:
                v_msg.set("Escribe el número de tu estación, solo con cifras.")
                e_station.focus()
                return
            if not token:
                v_msg.set("Escribe tu API Key.")
                e_token.focus()
                return
            v_msg.set("")
            b_ok.config(state="disabled")

            def done(res):
                station, error = res
                b_ok.config(state="normal")
                self.v_status.set("Falta configurar la estación y la API Key")
                if error:
                    v_msg.set(error)
                    return
                if not messagebox.askyesno(APP_NAME, f"Estación {station['id']}: {station['name']}\n"
                                                     f"Propietario: {station.get('owner') or '-'}\n"
                                                     f"Estado: {station.get('status') or '-'}\n\n"
                                                     "¿Es esta tu estación?", parent=win):
                    e_station.focus()
                    return
                self.v_station.set(str(sid))
                self.v_token.set(token)
                win.destroy()
                self.save_settings()

            self.run_bg("Comprobando la estación y la API Key…", lambda: check_access(sid, token), done)

        b_ok = ttk.Button(bts, text="Comprobar y continuar", style="Big.TButton", command=accept)
        b_ok.pack(side="right")
        ttk.Button(bts, text="Salir", command=self.destroy).pack(side="right", padx=6)
        ttk.Button(bts, text="Abrir SatNOGS Network",
                   command=lambda: webbrowser.open("https://network.satnogs.org/")).pack(side="left")
        win.bind("<Return>", accept)
        win.protocol("WM_DELETE_WINDOW", self.destroy)
        win.update_idletasks()
        win.geometry(f"+{self.winfo_rootx() + max(0, (self.winfo_width() - win.winfo_reqwidth()) // 2)}"
                     f"+{self.winfo_rooty() + 120}")
        win.grab_set()
        (e_token if v_station.get() else e_station).focus()

    # --------------------------------------------------------------- ajustes
    def read_settings(self):
        try:
            s = {
                "station_id": int(self.v_station.get()),
                "token": self.v_token.get().strip(),
                "horizon_hours": float(self.v_hours.get()),
                "min_elevation": float(self.v_minel.get()),
                "start_delay_minutes": float(self.v_delay.get()),
                "gap_minutes": self.settings.get("gap_minutes", 1),
                "allow_violators": self.v_viol.get(),
            }
        except ValueError:
            messagebox.showerror(APP_NAME, "Revisa los ajustes: estación, horas, elevación y minutos deben ser números.")
            return None
        if s["horizon_hours"] > MAX_HOURS:
            s["horizon_hours"] = MAX_HOURS
            self.v_hours.set(str(MAX_HOURS))
            self.v_status.set(f"SatNOGS solo admite observaciones a {MAX_HOURS} h vista: ajustado a {MAX_HOURS} h")
        self.settings = s
        return s

    def save_settings(self):
        if self.read_settings():
            save_json(SETTINGS_FILE, self.settings)
            self.v_status.set(f"Ajustes guardados en {SETTINGS_FILE}")
            # Estación nueva: hay que cargar su antena y sus datos
            if not self.busy and (not self.station or self.station["id"] != self.settings["station_id"]):
                self.load_data()

    # ----------------------------------------------------------------- datos
    def load_data(self):
        s = self.read_settings()
        if not s:
            return

        def work():
            self.bg_status("Descargando datos de la estación…")
            station = core.get_json(f"{core.NETWORK}/stations/{s['station_id']}/")
            self.bg_status("Descargando lista de satélites de SatNOGS DB…")
            sats = core.get_json(f"{core.DB}/satellites/")
            self.bg_status("Descargando transmisores de SatNOGS DB…")
            txs = core.get_json(f"{core.DB}/transmitters/")
            return station, sats, txs

        def done(res):
            station, sats, txs = res
            self.station = station
            self.violator_sats = {x["sat_id"] for x in sats if x.get("is_frequency_violator")}
            by_uuid = {t["uuid"]: t for t in txs}
            for b in self.buffer:
                if b["uuid"] in by_uuid:
                    b["violator"] = is_violator(by_uuid[b["uuid"]], self.violator_sats)
            self._save_buffer()
            self.tx_by_sat = {}
            for t in txs:
                self.tx_by_sat.setdefault(t["sat_id"], []).append(t)
            self.sats = sorted(
                ({"sat_id": x["sat_id"], "name": x["name"], "norad": x["norad_cat_id"],
                  "names": x.get("names") or "",
                  "ntx": sum(core.is_usable(t, station["antenna"]) for t in self.tx_by_sat.get(x["sat_id"], []))}
                 for x in sats if x.get("status") == "in orbit" and x["sat_id"] in self.tx_by_sat),
                key=lambda x: x["name"].lower())
            ants = ", ".join(f"{a['band']} {a['frequency'] / 1e6:.0f}-{a['frequency_max'] / 1e6:.0f} MHz"
                             for a in station["antenna"])
            self.l_station.config(text=f"#{station['id']} {station['name']} · {station['status']} · "
                                       f"Antena: {ants} · horizonte mín. {station['min_horizon']}° · "
                                       f"{station['future_observations']} observaciones futuras")
            self._refresh_sats()
            self.v_status.set(f"{len(self.sats)} satélites en órbita con transmisores cargados")

        self.run_bg("Cargando…", work, done)

    def _refresh_sats(self):
        text = self.v_search.get().strip().lower()
        only = self.v_compat.get()
        self.t_sat.delete(*self.t_sat.get_children())
        for s in self.sats:
            if only and not s["ntx"]:
                continue
            if text and text not in s["name"].lower() and text not in s["names"].lower() \
                    and text not in str(s["norad"]):
                continue
            self.t_sat.insert("", "end", iid=s["sat_id"], values=(s["name"], s["norad"], s["names"], s["ntx"]))

    def _selected_sat(self):
        sel = self.t_sat.selection()
        return next((s for s in self.sats if s["sat_id"] == sel[0]), None) if sel else None

    def _refresh_tx(self):
        self.t_tx.delete(*self.t_tx.get_children())
        sat = self._selected_sat()
        if not sat or not self.station:
            return
        txs = sorted(self.tx_by_sat.get(sat["sat_id"], []),
                     key=lambda t: (not core.is_usable(t, self.station["antenna"]), t.get("downlink_low") or 0))
        for t in txs:
            ok = core.is_usable(t, self.station["antenna"])
            viol = is_violator(t, self.violator_sats)
            status = t.get("status") if t.get("alive") else "muerto"
            tag = ("bad",) if not ok else ("viol",) if viol else ()
            self.t_tx.insert("", "end", iid=t["uuid"], tags=tag,
                             values=(("⚠" if viol else "✔") if ok else "", fmt_freq(t.get("downlink_low")), t.get("mode") or "-",
                                     int(t["baud"]) if t.get("baud") else "", status, t["description"]))

    # ---------------------------------------------------------------- buffer
    def add_to_buffer(self):
        sat = self._selected_sat()
        sel = self.t_tx.selection()
        if not sat or not sel:
            messagebox.showinfo(APP_NAME, "Selecciona un satélite y uno o varios transmisores.")
            return
        txs = {t["uuid"]: t for t in self.tx_by_sat.get(sat["sat_id"], [])}
        for uuid in sel:
            t = txs[uuid]
            if any(b["uuid"] == uuid for b in self.buffer):
                continue
            if not core.is_usable(t, self.station["antenna"]):
                if not messagebox.askyesno(APP_NAME, f"'{t['description']}' está fuera de la banda de tu antena "
                                                     f"o no está activo.\n¿Añadirlo de todos modos?"):
                    continue
            viol = is_violator(t, self.violator_sats)
            if viol and not self.v_viol.get():
                if not messagebox.askyesno(APP_NAME, f"'{t['description']}' está marcado en SatNOGS como "
                                                     "INFRACTOR DE FRECUENCIA.\n\nSatNOGS solo deja programarlo si "
                                                     "tu estación lo permite (ajustes de la estación en Network) y "
                                                     "aquí marcas 'Permitir infractores'. Si no, se omitirá al "
                                                     "encargar.\n\n¿Añadirlo de todos modos?"):
                    continue
            self.buffer.append({"sat_id": sat["sat_id"], "norad": sat["norad"], "name": sat["name"],
                                "uuid": uuid, "desc": t["description"], "freq": t.get("downlink_low"),
                                "mode": t.get("mode"), "priority": 1, "min_elevation": None,
                                "violator": viol})
        self._save_buffer()

    def _buf_selected(self):
        return [int(i) for i in self.t_buf.selection()]

    def change_prio(self, delta):
        for i in self._buf_selected():
            self.buffer[i]["priority"] = max(1, self.buffer[i]["priority"] + delta)
        sel = self.t_buf.selection()
        self._save_buffer()
        self.t_buf.selection_set(sel)

    def change_minel(self):
        idx = self._buf_selected()
        if not idx:
            return
        win = tk.Toplevel(self)
        win.title("Elevación mínima")
        win.transient(self)
        win.grab_set()
        ttk.Label(win, text="Elevación máxima mínima del pase (°)\n(vacío = la de ajustes):").pack(padx=12, pady=8)
        v = tk.StringVar(value=str(self.buffer[idx[0]].get("min_elevation") or ""))
        e = ttk.Entry(win, textvariable=v, width=8)
        e.pack()
        e.focus()

        def ok(*_):
            val = v.get().strip()
            try:
                val = float(val) if val else None
            except ValueError:
                return
            for i in idx:
                self.buffer[i]["min_elevation"] = val
            self._save_buffer()
            win.destroy()

        e.bind("<Return>", ok)
        ttk.Button(win, text="Aceptar", command=ok).pack(pady=8)

    def remove_from_buffer(self):
        for i in sorted(self._buf_selected(), reverse=True):
            del self.buffer[i]
        self._save_buffer()

    def clear_buffer(self):
        if self.buffer and messagebox.askyesno(APP_NAME, "¿Vaciar el buffer?"):
            self.buffer.clear()
            self._save_buffer()

    def save_list(self):
        if not self.buffer:
            return
        path = filedialog.asksaveasfilename(parent=self, initialdir=LISTS_DIR, defaultextension=".json",
                                            filetypes=[("Lista SatNOGS", "*.json")], title="Guardar lista")
        if path:
            save_json(path, self.buffer)
            self.v_status.set(f"Lista guardada: {path}")

    def open_list(self):
        path = filedialog.askopenfilename(parent=self, initialdir=LISTS_DIR,
                                          filetypes=[("Lista SatNOGS", "*.json")], title="Abrir lista")
        if not path:
            return
        data = load_json(path, None)
        if not isinstance(data, list):
            messagebox.showerror(APP_NAME, "Ese archivo no es una lista válida.")
            return
        if self.buffer and not messagebox.askyesno(APP_NAME, "¿Reemplazar el buffer actual por esta lista?\n"
                                                             "(No = añadirla al buffer actual)"):
            known = {b["uuid"] for b in self.buffer}
            self.buffer += [b for b in data if b["uuid"] not in known]
        else:
            self.buffer = data
        self._save_buffer()
        self.v_status.set(f"Lista cargada: {os.path.basename(path)}")

    def station_history_dialog(self):
        if not self.station:
            messagebox.showinfo(APP_NAME, "Espera a que terminen de cargarse los datos.")
            return
        win = tk.Toplevel(self)
        win.title("Transmisores usados en mi estación")
        win.geometry("980x520")
        win.transient(self)
        top = ttk.Frame(win, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Últimos").pack(side="left")
        v_days = tk.StringVar(value="30")
        ttk.Spinbox(top, from_=1, to=365, textvariable=v_days, width=5).pack(side="left", padx=4)
        ttk.Label(top, text="días").pack(side="left")
        tree = self._tree(win, [("name", "Satélite", 150), ("desc", "Transmisor", 300), ("mode", "Modo", 90),
                                ("freq", "MHz", 70), ("count", "Obs.", 45), ("good", "% buenas", 65),
                                ("last", "Última", 85), ("note", "Nota", 130)])
        tree.tag_configure("bad", foreground="#999")
        tree.tag_configure("viol", foreground="#b35c00")
        rows = {}

        def fill(res):
            entries, warning = res
            tree.delete(*tree.get_children())
            rows.clear()
            in_buf = {b["uuid"] for b in self.buffer}
            by_uuid = {t["uuid"]: t for txs in self.tx_by_sat.values() for t in txs}
            names = {x["sat_id"]: x for x in self.sats}
            pre = []
            for e in entries:
                t = by_uuid.get(e["uuid"])
                sat = names.get(e["sat_id"])
                e["name"] = sat["name"] if sat else e["tle_name"]
                if sat:
                    e["norad"] = sat["norad"]
                note, tag = "", ()
                if e["uuid"] in in_buf:
                    note, tag = "ya en el buffer", ("bad",)
                elif t is None or not core.is_usable(t, self.station["antenna"]):
                    note, tag = "inactivo / fuera de banda", ("bad",)
                elif is_violator(t, self.violator_sats):
                    note, tag = "⚠ infractor", ("viol",)
                elif e["done"] and e["good"] / e["done"] < 0.5:
                    note = "pocas buenas"
                else:
                    pre.append(e["uuid"])
                e["violator"] = bool(t and is_violator(t, self.violator_sats))
                pct = f"{100 * e['good'] / e['done']:.0f}%" if e["done"] else "-"
                tree.insert("", "end", iid=e["uuid"], tags=tag, values=(
                    e["name"], e["desc"], e["mode"] or "-", fmt_freq(e["freq"]), e["count"], pct,
                    e["last"][:10], note))
                rows[e["uuid"]] = e
            tree.selection_set(pre)
            lbl.config(text=f"{len(entries)} transmisores usados · {len(pre)} seleccionados "
                            "(utilizables, no infractores, ≥50 % buenas y que no estén ya en el buffer)")
            self.v_status.set(f"{len(entries)} transmisores usados en la estación")
            if warning:
                self.v_status.set(warning)
                messagebox.showwarning(APP_NAME, warning, parent=win)

        def query():
            try:
                days = max(1, min(365, int(v_days.get())))
            except ValueError:
                return
            sid, token = self.settings["station_id"], self.v_token.get().strip()
            self.run_bg("Consultando SatNOGS Network…",
                        lambda: station_transmitters(sid, days, token, self.bg_status),
                        lambda entries: win.winfo_exists() and fill(entries))

        def add_selected():
            known = {b["uuid"] for b in self.buffer}
            new = [rows[u] for u in tree.selection() if u in rows and u not in known]
            for e in new:
                self.buffer.append({"sat_id": e["sat_id"], "norad": e["norad"], "name": e["name"], "uuid": e["uuid"],
                                    "desc": e["desc"], "freq": e["freq"], "mode": e["mode"], "priority": 1,
                                    "min_elevation": None, "violator": e["violator"]})
            self._save_buffer()
            self.v_status.set(f"Añadidos {len(new)} transmisores usados en la estación")
            win.destroy()

        ttk.Button(top, text="Consultar", command=query).pack(side="left", padx=8)
        lbl = ttk.Label(top, text="", foreground="#555")
        lbl.pack(side="left", padx=8)
        bot = ttk.Frame(win, padding=6)
        bot.pack(fill="x")
        ttk.Label(bot, text="Ctrl/Mayús + clic para cambiar la selección.", foreground="#555").pack(side="left")
        ttk.Button(bot, text="Cerrar", command=win.destroy).pack(side="right")
        ttk.Button(bot, text="Añadir seleccionados al buffer", style="Big.TButton",
                   command=add_selected).pack(side="right", padx=6)
        ttk.Button(bot, text="Seleccionar todo",
                   command=lambda: tree.selection_set(tree.get_children())).pack(side="right")
        query()

    def _save_buffer(self):
        save_json(BUFFER_FILE, self.buffer)
        self._refresh_buffer()

    def _refresh_buffer(self):
        self.t_buf.delete(*self.t_buf.get_children())
        for i, b in enumerate(self.buffer):
            self.t_buf.insert("", "end", iid=str(i), values=(
                b["priority"], ("⚠ " if b.get("violator") else "") + b["name"], b["norad"], fmt_freq(b["freq"]), b["mode"] or "-",
                b["min_elevation"] if b["min_elevation"] is not None else "def.", b["desc"]))

    # ------------------------------------------------------------ planificar
    def _compute_plan(self, s):
        return compute_plan(s, self.buffer, self.bg_status)

    def _show_plan(self, states=None):
        self.plan_states = states or {}
        self.t_plan.delete(*self.t_plan.get_children())
        rows = [(p.start, str(i), p, (states or {}).get(i, "pendiente")) for i, p in enumerate(self.plan)]
        if getattr(self, "show_already", None) is None or self.show_already.get():
            rows += [(p.start, f"y{i}", p, "ya programada") for i, p in enumerate(getattr(self, "already", []))]
        for _, iid, p, state in sorted(rows, key=lambda r: r[0]):
            tag = ("ok" if state == "programada" else "err" if state.startswith("error")
                   else "old" if state == "ya programada" else "")
            self.t_plan.insert("", "end", iid=iid, tags=(tag,), values=(
                f"{p.start:%Y-%m-%d %H:%M:%S}", f"{p.end:%H:%M:%S}", p.name, f"{p.max_el:.0f}°",
                p.transmitter.get("mode") or "-", state))

    def _plan_detail(self, _event=None):
        sel = self.t_plan.selection()
        if not sel:
            return
        if sel[0].startswith("y"):
            p = self.already[int(sel[0][1:])]
            messagebox.showinfo(APP_NAME, f"{p.name} · {p.transmitter.get('mode') or ''}\n"
                                          f"{p.start:%Y-%m-%d %H:%M:%S} → {p.end:%H:%M:%S} UTC · el. máx {p.max_el:.0f}°"
                                          "\n\nEstado: ya programada en la estación")
            return
        i = int(sel[0])
        p = self.plan[i]
        messagebox.showinfo(APP_NAME, f"{p.name}  ·  {p.transmitter.get('description')}\n"
                                      f"{p.start:%Y-%m-%d %H:%M:%S} → {p.end:%H:%M:%S} UTC · el. máx {p.max_el:.0f}°\n\n"
                                      f"Estado: {getattr(self, 'plan_states', {}).get(i, 'pendiente')}")

    def calculate(self, then=None):
        if not self.buffer:
            messagebox.showinfo(APP_NAME, "El buffer está vacío: añade primero algún transmisor.")
            return
        s = self.read_settings()
        if not s:
            return

        def done(res):
            self.plan, n_existing, n_cand, missing, skipped, self.already = res
            self._show_plan()
            msg = (f"{len(self.plan)} observaciones nuevas · {len(self.already)} del buffer ya programadas "
                   f"· {n_existing} en total en la estación")
            if missing:
                msg += f" · sin TLE: {', '.join(map(str, missing))}"
            if skipped:
                msg += f" · omitidos: {', '.join(skipped)}"
            self.v_status.set(msg)
            if then:
                then()

        self.run_bg("Calculando pases…", lambda: self._compute_plan(s), done)

    def schedule_all(self):
        s = self.read_settings()
        if not s:
            return
        if not s["token"]:
            messagebox.showerror(APP_NAME, "Falta la API Key de SatNOGS Network "
                                           "(network.satnogs.org → tu perfil → API Key).")
            return
        self.calculate(then=self._confirm_and_send)

    def _confirm_and_send(self):
        if not self.plan:
            messagebox.showinfo(APP_NAME, "No hay observaciones nuevas que programar.")
            return
        lines = "\n".join(f"{p.start:%d/%m %H:%M} UTC  {p.name}  ({p.max_el:.0f}°)" for p in self.plan[:25])
        more = f"\n… y {len(self.plan) - 25} más" if len(self.plan) > 25 else ""
        if not messagebox.askyesno(APP_NAME, f"Se van a encargar {len(self.plan)} observaciones en la "
                                             f"estación {self.settings['station_id']}:\n\n{lines}{more}\n\n¿Continuar?"):
            return
        s, plan = self.settings, list(self.plan)

        def work():
            return send_plan(s, plan, self.bg_status)

        def done(states):
            self._show_plan(states)
            ok = sum(v == "programada" for v in states.values())
            self.v_status.set(f"{ok} de {len(plan)} observaciones programadas")
            messagebox.showinfo(APP_NAME, f"{ok} de {len(plan)} observaciones programadas correctamente."
                                + ("" if ok == len(plan) else
                                   "\nHaz doble clic en una fila con error para ver el motivo completo."
                                   f"\nRegistro: {LOG_FILE}"))

        self.run_bg("Encargando observaciones…", work, done)


def run_auto():
    """Programa el buffer guardado sin abrir ventanas (Programador de tareas)."""
    init_data_dir()
    s = {**DEFAULT_SETTINGS, **load_json(SETTINGS_FILE, {})}
    s["token"] = s["token"] or os.environ.get("SATNOGS_API_TOKEN", "")
    buffer = load_json(BUFFER_FILE, [])
    log("=== Ejecución automática ===")
    if not is_configured(s):
        log("Falta la estación o la API Key: abre el programa una vez para configurarlo.")
        return 1
    if not buffer:
        log("El buffer está vacío: no se hace nada.")
        return 1
    try:
        plan, n_existing, n_cand, missing, skipped, _already = compute_plan(s, buffer)
        log(f"{len(plan)} observaciones nuevas ({n_existing} ya programadas, {n_cand} pases útiles)")
        for x in skipped:
            log(f"Omitido: {x}")
        if plan:
            states = send_plan(s, plan)
            log(f"Programadas {sum(v == 'programada' for v in states.values())} de {len(plan)}")
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    if "--auto" in sys.argv:
        sys.exit(run_auto())
    App().mainloop()
