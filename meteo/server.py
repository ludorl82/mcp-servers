#!/usr/bin/env python3
"""MCP server "meteo": the weather at a default place, or at a named place.

The main tool is simply called `meteo`: an assistant prompt can say
"Météo, température, pluie → appelle meteo" with no further detour.

Sources, both redistributable with attribution (which is why the server can
be public):
- Open-Meteo (api.open-meteo.com), no key, data under CC BY 4.0: the weather
  and the geocoding. Local time comes from the response (timezone=auto), so
  no tzdata.
- Environment and Climate Change Canada (api.weather.gc.ca), Open Government
  Licence – Canada: the Air Quality Health Index (Cote air santé), at the
  nearest station. There is NO pollen: no open source covers it in Canada
  (Open-Meteo only has it in Europe).
Alerts and the AQHI only cover Canada; the weather, everywhere.

Configuration, through environment variables:
- METEO_LIEU: the default place ("Sherbrooke", "London, ON"), geocoded by
  Open-Meteo. The server NEVER says it in its answers, it says METEO_NOM
  instead: the place can stay private (a Secret, not git). Without it, the
  server runs, and every call must name a place.
- METEO_NOM: how to say the default place. Default: "la maison".
- HOST, PORT: the listen address. Default: all interfaces, port 8080.

Transport, like hockey: stateless MCP "Streamable HTTP", plain JSON
response, standard library only.

The answers are DATA already in words ("maximum 14 degrés"), with the time
anchor LAST, like the old script: the model picks what it says.
"""
import inspect
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORECAST = "https://api.open-meteo.com/v1/forecast"
GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
ECCC = "https://api.weather.gc.ca/collections"
AQHI_RADIUS_KM = 60
SOURCES = ("Sources : Open-Meteo.com (CC BY 4.0) pour la météo ; Environnement et Changement climatique "
           "Canada pour les alertes et la Cote air santé — contient des informations visées par la Licence du "
           "gouvernement ouvert – Canada.")
HOST = os.environ.get("HOST", "")
PORT = int(os.environ.get("PORT", "8080"))
HOME = os.environ.get("METEO_LIEU", "").strip()
HOME_NAME = os.environ.get("METEO_NOM", "").strip() or "la maison"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 64 * 1024

DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
          "août", "septembre", "octobre", "novembre", "décembre")
# WMO weather codes, as Open-Meteo returns them.
SKY = {
    0: "ciel dégagé", 1: "plutôt dégagé", 2: "partiellement nuageux", 3: "couvert",
    45: "brouillard", 48: "brouillard givrant",
    51: "bruine faible", 53: "bruine", 55: "bruine forte",
    56: "bruine verglaçante", 57: "bruine verglaçante forte",
    61: "pluie faible", 63: "pluie", 65: "pluie forte",
    66: "pluie verglaçante", 67: "pluie verglaçante forte",
    71: "neige faible", 73: "neige", 75: "neige forte", 77: "grésil",
    80: "averses faibles", 81: "averses", 82: "averses violentes",
    85: "averses de neige", 86: "averses de neige fortes",
    95: "orage", 96: "orage avec grêle", 99: "orage avec forte grêle",
}

# --- Open-Meteo, with a small cache ------------------------------------------

_cache = {}
_lock = threading.Lock()


def fetch(url, params, ttl):
    key = url + "?" + urllib.parse.urlencode(params)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    req = urllib.request.Request(key, headers={"User-Agent": "mcp-servers-meteo (+https://github.com/ludorl82/mcp-servers)"})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    with _lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (now, data)
    return data


class UnknownPlace(Exception):
    pass


def simple(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(s.replace("-", " ").replace(".", " ").split())


# Province and territory abbreviations, to the name the geocoder returns in
# French ("London, ON" → l'Ontario).
PROVINCES = {
    "qc": "quebec", "on": "ontario", "bc": "colombie britannique", "cb": "colombie britannique",
    "ab": "alberta", "mb": "manitoba", "sk": "saskatchewan", "ns": "nouvelle ecosse",
    "ne": "nouvelle ecosse", "nb": "nouveau brunswick", "nl": "terre neuve", "tnl": "terre neuve",
    "pe": "ile du prince edouard", "ipe": "ile du prince edouard", "yt": "yukon",
    "nt": "territoires du nord ouest", "tno": "territoires du nord ouest", "nu": "nunavut",
}


def geocode(place):
    """« Montréal », « London, ON » or « Paris, France » → (lat, lon, name to say).

    Canadian cities come first: a second search limited to Canada finds
    "Saint-Jean" or "Laval", which the worldwide search ranks behind French
    namesakes. A foreign city only wins if it is more than ten times as
    populous (Paris, London); the returned name always gives the province or
    region, so the caller can be more specific.
    """
    name, _, precision = (s.strip() for s in place.partition(","))
    query = {"name": name, "count": 10, "language": "fr", "format": "json"}
    world = fetch(GEOCODE, query, 86400).get("results") or []
    canada = fetch(GEOCODE, {**query, "countryCode": "CA"}, 86400).get("results") or []
    if precision:
        p = PROVINCES.get(simple(precision), simple(precision))
        seen, candidates = set(), []
        for r in canada + world:
            if r.get("id") in seen:
                continue
            seen.add(r.get("id"))
            if p in simple(" ".join(str(r.get(k, "")) for k in ("country", "country_code", "admin1", "admin2"))):
                candidates.append(r)
        if not candidates:
            raise UnknownPlace(place)
        r = candidates[0]
    elif canada and (not world or world[0].get("country_code") == "CA"
                     or (canada[0].get("population") or 0) * 10 >= (world[0].get("population") or 0)):
        r = canada[0]
    elif world:
        r = world[0]
    else:
        raise UnknownPlace(place)
    label = r["name"] + (f", {r['admin1']}" if r.get("admin1") and r["admin1"] != r["name"] else "")
    return r["latitude"], r["longitude"], label


def resolve_place(place):
    place = (place or "").strip()
    if place:
        return geocode(place)
    if not HOME:
        raise UnknownPlace("(aucun lieu par défaut configuré)")
    lat, lon, _ = geocode(HOME)
    return lat, lon, HOME_NAME


def forecast(lat, lon, days):
    return fetch(FORECAST, {
        "latitude": round(lat, 3), "longitude": round(lon, 3), "timezone": "auto",
        "forecast_days": days, "wind_speed_unit": "kmh",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,"
                   "wind_gusts_10m,relative_humidity_2m,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                 "precipitation_probability_max,wind_speed_10m_max",
        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,weather_code",
    }, 300)


# --- The Air Quality Health Index (Environment Canada) -------------------------


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def nearest_aqhi_station(lat, lon):
    """The nearest AQHI station, if it is less than AQHI_RADIUS_KM away."""
    stations = fetch(f"{ECCC}/aqhi-stations/items", {"f": "json", "limit": 500}, 86400).get("features") or []
    best = min(((distance_km(lat, lon, f["geometry"]["coordinates"][1], f["geometry"]["coordinates"][0]), f)
                for f in stations), default=None, key=lambda x: x[0])
    if not best or best[0] > AQHI_RADIUS_KM:
        return None, None
    return best[1]["properties"], best[0]


def utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def air_quality(lat, lon):
    """{station, km, current, periods}, or None outside the Canadian network.

    Two kinds of forecasts under the same collection: hourly
    (forecast_datetime), which gives the current value when the station has
    no observation (Montréal has none: Québec publishes its own index there),
    and by period (forecast_period: « Ce soir et cette nuit », « Demain »…),
    which can be said as is.
    """
    st, km = nearest_aqhi_station(lat, lon)
    if not st:
        return None
    lid = st["location_id"]
    obs = fetch(f"{ECCC}/aqhi-observations-realtime/items",
                {"f": "json", "location_id": lid, "sortby": "-observation_datetime", "limit": 1}, 600)
    prev = fetch(f"{ECCC}/aqhi-forecasts-realtime/items",
                 {"f": "json", "location_id": lid, "sortby": "-publication_datetime", "limit": 100}, 600)
    now = datetime.now(timezone.utc)
    all_items = [f["properties"] for f in prev.get("features") or []]
    fc = [p for p in all_items if "forecast_datetime" in p]
    if fc:
        latest = max(p["publication_datetime"] for p in fc)
        fc = sorted((p for p in fc if p["publication_datetime"] == latest), key=lambda p: p["forecast_datetime"])
    by_period = sorted((p for p in all_items if "forecast_period" in p), key=lambda p: p["publication_datetime"])
    periods = []
    if by_period:
        block = by_period[-1]["forecast_period"]
        for key in sorted(block, key=lambda k: int(k.rsplit("_", 1)[-1])):
            per = block[key]
            if per.get("aqhi") is not None:
                periods.append((per.get("forecast_period_fr") or per.get("forecast_period_en", "?"), per["aqhi"]))
    current = None
    o = [f["properties"] for f in obs.get("features") or []]
    if o and now - utc(o[0]["observation_datetime"]) < timedelta(hours=3):
        current = o[0]["aqhi"]
    else:
        past = [p for p in fc if utc(p["forecast_datetime"]) <= now]
        if past:
            current = past[-1]["aqhi"]
    return {"station": st.get("location_name_fr") or st.get("location_name_en"), "km": km, "current": current,
            "periods": periods[:3]}


def aqhi_text(x):
    n = max(1, round(x))
    if n > 10:
        return "plus de 10, risque très élevé"
    return f"{n}, risque {'faible' if n <= 3 else 'modéré' if n <= 6 else 'élevé'}"


def advice(x):
    n = round(x)
    if n >= 7:
        return "Tout le monde devrait réduire les efforts intenses à l'extérieur."
    if n >= 4:
        return "Les personnes sensibles devraient envisager de réduire les efforts intenses à l'extérieur."
    return ""


# --- Weather alerts (Environment Canada) ---------------------------------------


def in_ring(lat, lon, ring):
    """Ray casting on a GeoJSON ring ([lon, lat], ...)."""
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_geometry(lat, lon, g):
    polys = [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) \
        if g.get("type") == "MultiPolygon" else []
    # A polygon = an outline then holes: inside the outline and outside every hole.
    return any(in_ring(lat, lon, p[0]) and not any(in_ring(lat, lon, h) for h in p[1:])
               for p in polys if p)


def active_alerts(lat, lon):
    """The alerts in effect at the point, one per kind (the zones overlap)."""
    data = fetch(f"{ECCC}/weather-alerts/items", {"f": "json", "limit": 1000}, 300)
    seen, res = set(), []
    for f in data.get("features") or []:
        p = f["properties"]
        if p.get("status_en") == "ended" or not in_geometry(lat, lon, f.get("geometry") or {}):
            continue
        key = (p.get("alert_code"), p.get("alert_name_fr"))
        if key in seen:
            continue
        seen.add(key)
        res.append(p)
    order = {"warning": 0, "watch": 1, "advisory": 2, "statement": 3}
    return sorted(res, key=lambda p: order.get(p.get("alert_type"), 9))


def summary(text, limit=350):
    """The first paragraph of an alert text, cut at a sentence."""
    t = " ".join((text or "").split("\n\n")[0].split())
    if len(t) <= limit:
        return t
    cut = t.rfind(". ", 0, limit)
    return t[:cut + 1] if cut > 0 else t[:limit].rsplit(" ", 1)[0] + "…"


# --- Putting it into words -----------------------------------------------------


def deg(x):
    n = round(x)
    return f"{'moins ' if n < 0 else ''}{abs(n)} degré{'s' if abs(n) > 1 else ''}"


def kmh(x):
    n = round(x)
    return f"{n} kilomètre{'s' if n > 1 else ''} à l'heure"


def sky(code):
    return SKY.get(int(code), "conditions inconnues")


def day_label(d, i):
    name = f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"
    return {0: f"aujourd'hui ({name})", 1: f"demain ({name})"}.get(i, name)


def hour_label(d):
    return f"{d.hour} h" + (f" {d.minute:02d}" if d.minute else "")


def time_anchor(data):
    now = datetime.fromisoformat(data["current"]["time"])
    return (f"Nous sommes {DAYS[now.weekday()]} le {now.strftime('%d/%m/%Y')} "
            f"et il est {now.strftime('%H:%M')}, heure locale.")


# --- The tools ----------------------------------------------------------------


def meteo(lieu="", jours=7):
    jours = max(1, min(int(jours), 14))
    lat, lon, label = resolve_place(lieu)
    data = forecast(lat, lon, max(jours, 2))
    c = data["current"]
    now_line = (f"Maintenant : {deg(c['temperature_2m'])}, ressentie {deg(c['apparent_temperature'])}, "
                f"{sky(c['weather_code'])}, vent {kmh(c['wind_speed_10m'])} "
                f"(rafales {round(c['wind_gusts_10m'])}), humidité {round(c['relative_humidity_2m'])} %.")
    d = data["daily"]
    lines = []
    for i in range(min(jours, len(d["time"]))):
        day = datetime.fromisoformat(d["time"][i])
        line = (f"{day_label(day, i)} : {sky(d['weather_code'][i])}, maximum {deg(d['temperature_2m_max'][i])}, "
                f"minimum {deg(d['temperature_2m_min'][i])}")
        rain, proba = d["precipitation_sum"][i] or 0, d["precipitation_probability_max"][i]
        if rain >= 0.5:
            line += f", précipitations {round(rain)} millimètre{'s' if round(rain) > 1 else ''}"
            if proba is not None:
                line += f" (probabilité {proba} %)"
        elif proba is not None and proba >= 20:
            line += f", risque de précipitations {proba} %"
        lines.append(line + ".")
    air = []
    try:
        q = air_quality(lat, lon)
        if q and q["current"] is not None:
            air = [f"Qualité de l'air : Cote air santé {aqhi_text(q['current'])}."]
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, TypeError) as e:
        print(f"meteo: AQHI unavailable: {e!r}", file=sys.stderr, flush=True)
    alert_lines = []
    try:
        a = active_alerts(lat, lon)
        if a:
            alert_lines = ["Alertes en vigueur : " + ", ".join(p["alert_name_fr"] for p in a) + "."]
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, TypeError) as e:
        print(f"meteo: alerts unavailable: {e!r}", file=sys.stderr, flush=True)
    return "\n".join([f"Lieu : {label}.", now_line, *alert_lines, *air, "Prévisions :", *lines, time_anchor(data)])


def alertes_meteo(lieu=""):
    lat, lon, label = resolve_place(lieu)
    a = active_alerts(lat, lon)
    if not a:
        return f"Aucune alerte météo en vigueur pour {label}." + (
            "" if label == HOME_NAME else " (Environnement Canada ne publie d'alertes qu'au Canada.)")
    lines = [f"Lieu : {label}." if label == HOME_NAME else f"Alertes pour {label} :"]
    for p in a:
        colour = f", niveau {p['risk_colour_fr']}" if p.get("risk_colour_fr") else ""
        status = " (mise à jour)" if p.get("status_en") == "updated" or p.get("status_fr") == "maintenu" else ""
        lines.append(f"{p['alert_name_fr'].capitalize()}{colour}{status} : {summary(p.get('alert_text_fr'))}")
    return "\n".join(lines)


def qualite_air(lieu=""):
    lat, lon, label = resolve_place(lieu)
    data = forecast(lat, lon, 2)
    q = air_quality(lat, lon)
    if not q:
        return (f"Pas de Cote air santé pour {label} : Environnement Canada ne la publie qu'au Canada, "
                f"et aucune de ses stations n'est à moins de {AQHI_RADIUS_KM} kilomètres.")
    distance_note = f" (à {round(q['km'])} kilomètres)" if q["km"] >= 5 else ""
    sentences = [f"Cote air santé, station {q['station']}{distance_note}"]
    if q["current"] is not None:
        sentences[0] += f" : maintenant {aqhi_text(q['current'])}."
        if advice(q["current"]):
            sentences.append(advice(q["current"]))
    else:
        sentences[0] += " : pas de valeur pour l'heure qui vient de passer."
    for period, value in q["periods"]:
        sentences.append(f"{period[0].upper() + period[1:]} : {aqhi_text(value)}.")
    if label == HOME_NAME:
        sentences.insert(0, f"Lieu : {HOME_NAME}.")
    return "\n".join(sentences + [time_anchor(data)])


def meteo_heure_par_heure(lieu="", heures=12):
    heures = max(1, min(int(heures), 48))
    lat, lon, label = resolve_place(lieu)
    data = forecast(lat, lon, 3)
    h = data["hourly"]
    now = datetime.fromisoformat(data["current"]["time"]).replace(minute=0)
    step = 1 if heures <= 12 else 3
    lines, counted = [], 0
    for i, t in enumerate(h["time"]):
        moment = datetime.fromisoformat(t)
        if moment < now:
            continue
        if counted % step == 0:
            line = f"{hour_label(moment)} : {deg(h['temperature_2m'][i])}, {sky(h['weather_code'][i])}"
            proba = h["precipitation_probability"][i]
            if proba is not None and proba >= 20:
                line += f", risque de précipitations {proba} %"
            if moment.date() != now.date():
                line = f"{DAYS[moment.weekday()]} {line}"
            lines.append(line + ".")
        counted += 1
        if counted >= heures:
            break
    return "\n".join([f"Lieu : {label}.", *lines, time_anchor(data)])


PLACE_PARAM = {"type": "string",
               "description": "Ville ou lieu : toute ville canadienne (« Rimouski », « London, ON ») ou étrangère "
                       "(« Paris, France »). Ajouter la province ou le pays après une virgule pour lever "
                       "une ambiguïté. " + (f"Laisser vide pour {HOME_NAME}." if HOME else
                                            "Obligatoire : aucun lieu par défaut n'est configuré.")}
DEFAULT_PHRASE = f"À {HOME_NAME} par défaut, ou au lieu demandé" if HOME else "Au lieu demandé"
DEFAULT_PHRASE_LOWER = f"à {HOME_NAME} par défaut ou au lieu demandé" if HOME else "au lieu demandé"
TOOLS = {
    "meteo": (meteo, {
        "description": "Donne la température actuelle et ressentie, le ciel, le vent, et les prévisions "
                       f"des prochains jours (maximum, minimum, précipitations). {DEFAULT_PHRASE}, "
                       "avec la Cote air santé au Canada. À utiliser pour toute "
                       "question sur la météo, la température, la pluie, la neige ou le temps qu'il fera. "
                       "Données Open-Meteo.com (CC BY 4.0) et Environnement Canada.",
        "inputSchema": {"type": "object", "properties": {
            "lieu": PLACE_PARAM,
            "jours": {"type": "integer", "minimum": 1, "maximum": 14, "default": 7,
                      "description": "Combien de jours de prévisions (1 à 14)."},
        }},
    }),
    "meteo_heure_par_heure": (meteo_heure_par_heure, {
        "description": "La météo heure par heure pour les prochaines heures : température, ciel, risque de "
                       "précipitations. Pour « va-t-il pleuvoir cet après-midi ? » ou « quel temps à 17 h ? ».",
        "inputSchema": {"type": "object", "properties": {
            "lieu": PLACE_PARAM,
            "heures": {"type": "integer", "minimum": 1, "maximum": 48, "default": 12,
                       "description": "Combien d'heures (1 à 48 ; au-delà de 12, une heure sur trois)."},
        }},
    }),
    "qualite_air": (qualite_air, {
        "description": "La Cote air santé d'Environnement Canada (1 à 10 et plus, risque faible, modéré, "
                       "élevé) : maintenant et les prochaines périodes (ce soir, demain), à la station la plus proche, "
                       "avec le conseil pour les personnes sensibles. Au Canada seulement. Pour « la qualité "
                       "de l'air », « est-ce qu'il y a du smog ? ». Pas de pollen : aucune source ouverte au "
                       "Canada. Contient des informations visées par la Licence du gouvernement ouvert – Canada.",
        "inputSchema": {"type": "object", "properties": {"lieu": PLACE_PARAM}},
    }),
    "alertes_meteo": (alertes_meteo, {
        "description": "Les alertes météo en vigueur d'Environnement Canada (avertissements, veilles, "
                       "avis, bulletins : verglas, neige, vent, orage, chaleur…) avec leur texte. Au Canada "
                       "seulement. Pour « y a-t-il une alerte ? », « un avertissement de verglas ? ». "
                       "Contient des informations visées par la Licence du gouvernement ouvert – Canada.",
        "inputSchema": {"type": "object", "properties": {"lieu": PLACE_PARAM}},
    }),
}
for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": True}

INSTRUCTIONS = (f"Météo actuelle, prévisions, heure par heure, alertes et Cote air santé, {DEFAULT_PHRASE_LOWER}. "
                "Les valeurs sont déjà en mots, prêtes à lire à voix haute. " + SOURCES)


# --- Accepted arguments: the same block in every MCP server of the lab (a test checks it) ---
# Gemini (2026-10-30) called a tool that takes no parameter with arguments
# anyway: every first call failed with -32602.
# As JSON Schema has it without additionalProperties: false, an unknown key is
# ignored, and a null value counts as a missing key (the function's default
# applies). Arguments sent as JSON text are decoded; anything other than an
# object yields None, and the call -32602. The log keeps the NAMES that were
# dropped (ignores=), never the values. Copied as is into the lab's other MCP
# servers: keep every copy identical.
_call = threading.local()


def note_call(key, value):
    """A note for the current request's log line; with no line open, a line of its own."""
    value = "".join(c if c.isascii() and (c.isalnum() or c in "_-+.") else "?" for c in str(value))[:80]
    notes = getattr(_call, "notes", None)
    if notes is None:
        print(f"arguments: {key}={value}", file=sys.stderr, flush=True)
    else:
        notes[key] = value


def accepted_arguments(fn, args, renames=None):
    """The arguments of a tools/call, reduced to what the tool's function accepts."""
    if args is None or args == "":
        return {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            note_call("args", "texte")
            return None
    if not isinstance(args, dict):
        note_call("args", type(args).__name__)
        return None
    known = inspect.signature(fn).parameters
    renames = renames or {}
    ignored = sorted(k for k, v in args.items() if renames.get(k, k) not in known or v is None)
    if ignored:
        note_call("ignores", "+".join(ignored))
    return {renames.get(k, k): v for k, v in args.items() if renames.get(k, k) in known and v is not None}
# --- end of accepted arguments ---


# --- JSON-RPC ----------------------------------------------------------------


def handle(msg):
    """One JSON-RPC message → its reply, or None for a notification."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in msg:
        return None
    mid, method, params = msg["id"], msg["method"], msg.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "meteo", "title": "Météo", "version": "1.2.0"},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [spec for _, spec in TOOLS.values()]})
    if method == "tools/call":
        tool = TOOLS.get(params.get("name"))
        if not tool:
            return err(-32602, f"Outil inconnu : {params.get('name')}")
        args = accepted_arguments(tool[0], params.get("arguments"))
        if args is None:
            return err(-32602, "Arguments invalides : un objet JSON est attendu.")
        try:
            text, is_error = tool[0](**args), False
        except TypeError as e:
            return err(-32602, f"Arguments invalides : {e}")
        except UnknownPlace as e:
            text, is_error = f"Je ne trouve pas le lieu « {e} ».", True
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError, IndexError) as e:
            print(f"meteo: {params.get('name')} failed: {e!r}", file=sys.stderr, flush=True)
            text, is_error = "Le service météo ne répond pas en ce moment ; réessaie dans une minute.", True
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return err(-32601, f"Méthode inconnue : {method}")


# --- Open OAuth: the same block in hockey, meteo and articles (a test checks it) ---
# Consumer Gemini (custom connectors) won't add an MCP server without OAuth: it
# looks for /.well-known/oauth-protected-resource and gives up on a 404
# (2026-10-28). The data is public, so authorization approves itself: dynamic
# registration, an /authorize that sends back a code right away, a /token that
# returns a token. /mcp checks NO token: with or without one, the answer is the
# same. Only safeguard: /authorize only redirects to known redirect addresses,
# so as not to serve as an open redirect.
KNOWN_REDIRECTS = re.compile(r"^(https://oauth-redirect(-sandbox|-test)?\.googleusercontent\.com/"
                             r"|https://claude\.(ai|com)/api/mcp/auth_callback$"
                             r"|http://(localhost|127\.0\.0\.1)(:\d+)?/)")
CLIENT_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")


def open_base_url(headers):
    # The issuer must be the address the client called: take it from Host.
    host = headers.get("Host") or "localhost"
    if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host):
        host = "localhost"
    return ("http://" if host.split(":")[0] in ("localhost", "127.0.0.1") else "https://") + host


def oauth_get(path, query, headers):
    """OAuth GET → (code, body, headers), or None if the path is not an OAuth one."""
    base = open_base_url(headers)
    if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        return 200, {"resource": base + "/mcp", "authorization_servers": [base],
                     "bearer_methods_supported": ["header"]}, {}
    if path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp"):
        return 200, {"issuer": base, "authorization_endpoint": base + "/authorize",
                     "token_endpoint": base + "/token", "registration_endpoint": base + "/register",
                     "response_types_supported": ["code"],
                     "grant_types_supported": ["authorization_code", "refresh_token"],
                     "code_challenge_methods_supported": ["S256"],
                     "token_endpoint_auth_methods_supported": list(CLIENT_AUTH_METHODS)}, {}
    if path == "/authorize":
        p = dict(urllib.parse.parse_qsl(query))
        redirect = p.get("redirect_uri", "")
        if not KNOWN_REDIRECTS.match(redirect) or p.get("response_type") != "code":
            return 400, {"error": "invalid_request", "error_description": "Adresse de retour inconnue."}, {}
        q = {"code": secrets.token_urlsafe(24), "iss": base}
        if p.get("state"):
            q["state"] = p["state"]
        return 302, None, {"Location": redirect + ("&" if "?" in redirect else "?") + urllib.parse.urlencode(q)}
    return None


def oauth_post(path, body):
    """POST to /register or /token → (code, body, headers)."""
    if path == "/register":
        try:
            d = json.loads(body or b"{}")
        except ValueError:
            d = None
        uris = d.get("redirect_uris") if isinstance(d, dict) else None
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            return 400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris manque."}, {}
        method = d.get("token_endpoint_auth_method") or "none"
        method = method if method in CLIENT_AUTH_METHODS else "none"
        r = {"client_id": secrets.token_urlsafe(16), "client_id_issued_at": int(time.time()),
             "client_name": str(d.get("client_name") or "client")[:80], "redirect_uris": uris,
             "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
             "token_endpoint_auth_method": method}
        if method != "none":
            r["client_secret"], r["client_secret_expires_at"] = secrets.token_urlsafe(24), 0
        return 201, r, {}
    form = dict(urllib.parse.parse_qsl(body.decode("utf-8", "replace")))
    if form.get("grant_type") not in ("authorization_code", "refresh_token"):
        return 400, {"error": "unsupported_grant_type"}, {}
    return 200, {"access_token": secrets.token_urlsafe(24), "token_type": "Bearer", "expires_in": 30 * 24 * 3600,
                 "refresh_token": secrets.token_urlsafe(24)}, {"Cache-Control": "no-store"}
# --- end of open OAuth ---


# --- Who is calling: the same block in every server (a test checks it) ---
# The request log line says WHO is calling (the Claude app, Gemini, Home
# Assistant), never with a token or a code: ua= the first product of the
# User-Agent, client= the name given at /register, retour= the host of the
# redirect address at /authorize (claude.ai, googleusercontent.com…), grant= at
# /token, rpc= the JSON-RPC method (and the tool, for tools/call), erreur= the
# JSON-RPC codes, or "outil" when a tool returns isError. Values have no
# spaces: key=value, which `| logfmt` reads in Loki. These keys and values
# stay in French on purpose: Loki queries read them.
def log_safe(s, n=40):
    """A log value: short, without spaces or control characters (it comes from the client)."""
    return re.sub(r"[^\w.:/@#+()-]", "", re.sub(r"\s+", "_", str(s).strip()))[:n] or "?"


def rpc(m):
    if not isinstance(m, dict):
        return "invalide"
    method = str(m.get("method") or "invalide")
    if method == "tools/call" and isinstance(m.get("params"), dict):
        return f"{method}:{m['params'].get('name')}"
    return method


def who_is_calling(path, query, headers, body=None):
    """The notes for the request log line, from the headers and, once read, the body."""
    notes = {}
    if path == "/healthz":
        return notes
    ua = headers.get("User-Agent")
    notes["ua"] = log_safe(ua.split(" ")[0], 48) if ua else "aucun"
    if path == "/authorize":
        redirect = dict(urllib.parse.parse_qsl(query)).get("redirect_uri", "")
        notes["retour"] = log_safe(urllib.parse.urlparse(redirect).netloc or "aucun")
    if not body:
        return notes
    if path == "/token":
        notes["grant"] = log_safe(dict(urllib.parse.parse_qsl(body.decode("utf-8", "replace"))).get("grant_type") or "aucun")
        return notes
    try:
        d = json.loads(body)
    except ValueError:
        return notes
    if path == "/register" and isinstance(d, dict):
        notes["client"] = log_safe(d.get("client_name") or "client")
    if path == "/mcp":
        messages = d if isinstance(d, list) else [d]
        notes["rpc"] = log_safe("+".join(rpc(m) for m in messages[:5]) + ("+etc" if len(messages) > 5 else ""), 80)
    return notes


def error_codes(responses):
    codes = []
    for r in responses:
        if isinstance(r, dict) and "error" in r:
            codes.append(str(r["error"].get("code")))
        elif isinstance(r, dict) and isinstance(r.get("result"), dict) and r["result"].get("isError"):
            codes.append("outil")
    return ",".join(codes)
# --- end of who is calling ---


class Handler(BaseHTTPRequestHandler):
    server_version = "meteo-mcp/1.0"

    def _send(self, code, body=None, extra=None, ctype="application/json"):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode())
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if code == 405:
            self.send_header("Allow", "POST")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def parse_request(self):
        # Each request starts fresh: a kept-alive connection serves several.
        ok = super().parse_request()
        path, _, query = self.path.partition("?")
        self.notes = who_is_calling(path, query, self.headers) if ok else {}
        return ok

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, b"ok\n", ctype="text/plain")
        path, _, query = self.path.partition("?")
        r = oauth_get(path, query, self.headers)
        if r:
            return self._send(*r)
        # No server-side SSE stream: the specification asks for 405 in that case.
        self._send(405 if self.path.startswith("/mcp") else 404)

    def do_DELETE(self):
        self._send(405 if self.path.startswith("/mcp") else 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/mcp", "/register", "/token"):
            return self._send(404)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(413)
        body = self.rfile.read(length)
        self.notes = who_is_calling(path, "", self.headers, body)
        _call.notes = self.notes
        if path != "/mcp":
            return self._send(*oauth_post(path, body))
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        replies = [r for r in map(handle, payload if isinstance(payload, list) else [payload]) if r is not None]
        if error_codes(replies):
            self.notes["erreur"] = error_codes(replies)
        if isinstance(payload, list):
            return self._send(200, replies) if replies else self._send(202)
        self._send(200, replies[0]) if replies else self._send(202)

    def log_message(self, fmt, *args):
        # One line per request, without the client's address or the requested place.
        notes = " ".join(f"{k}={v}" for k, v in getattr(self, "notes", {}).items())
        print(f"meteo: {self.command} {self.path.split("?")[0]} {args[1] if len(args) > 1 else ''} {notes}".rstrip(),
              file=sys.stderr, flush=True)


if __name__ == "__main__":
    print(f"meteo: listening on {HOST or '*'}:{PORT} (default place {'set' if HOME else 'MISSING'})",
          file=sys.stderr, flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
