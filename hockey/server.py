#!/usr/bin/env python3
"""MCP server "hockey": the seven Canadian NHL teams.

Schedule, live score, results with the scorers, standings and player
statistics, for a default team (the Canadiens, or HOCKEY_EQUIPE) and for the
six others on request. The data comes from the public NHL API
(api-web.nhle.com), with no key: the server holds no secret and only reads.

Configuration, through environment variables:
- HOCKEY_EQUIPE: the default team, by name, city or abbreviation
  ("Oilers", "Edmonton", "EDM"). Default: the Canadiens.
- HOST, PORT: the listen address. Default: all interfaces, port 8080.

Transport: MCP "Streamable HTTP" cut down to the bare minimum. A POST to
/mcp carries a JSON-RPC message (or a batch); the response is plain JSON,
never an SSE stream, and the server keeps no session: each request stands
alone. The specification allows it and it avoids any dependency: the
standard library only, so a stock python image and no pip at startup.

The answers are written to be READ ALOUD: short sentences in French, no
tables, Eastern time.
"""
import inspect
import json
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
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "https://api-web.nhle.com/v1"
HOST = os.environ.get("HOST", "")
PORT = int(os.environ.get("PORT", "8080"))
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 64 * 1024

DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
          "août", "septembre", "octobre", "novembre", "décembre")
TYPES = {1: "match préparatoire", 3: "match des séries"}
DIVISIONS = {"Atlantic": "Atlantique", "Metropolitan": "Métropolitaine", "Central": "Centrale", "Pacific": "Pacifique"}
CONFERENCES = {"Eastern": "l'Est", "Western": "l'Ouest"}
POSITIONS = {"C": "centre", "L": "ailier gauche", "R": "ailier droit", "D": "défenseur", "G": "gardien"}

# The seven Canadian teams: how to name them, and whether the subject is
# plural ("les Oilers reçoivent") or singular ("le Canadien reçoit").
TEAMS = {
    "MTL": ("le Canadien", False, ("canadien", "canadiens", "habs", "montreal", "tricolore", "ch")),
    "TOR": ("les Maple Leafs", True, ("maple leafs", "leafs", "toronto")),
    "OTT": ("les Sénateurs", True, ("senateurs", "senators", "sens", "ottawa")),
    "WPG": ("les Jets", True, ("jets", "winnipeg")),
    "CGY": ("les Flames", True, ("flames", "calgary")),
    "EDM": ("les Oilers", True, ("oilers", "edmonton")),
    "VAN": ("les Canucks", True, ("canucks", "vancouver")),
}
# The full name, to state the default team in the descriptions.
FULL_NAMES = {"MTL": "le Canadien de Montréal", "TOR": "les Maple Leafs de Toronto",
              "OTT": "les Sénateurs d'Ottawa", "WPG": "les Jets de Winnipeg",
              "CGY": "les Flames de Calgary", "EDM": "les Oilers d'Edmonton",
              "VAN": "les Canucks de Vancouver"}
DEFAULT = "MTL"
ALL_WORDS = ("toutes", "tous", "canadiennes", "equipes canadiennes", "toutes les equipes")


class UnknownTeam(Exception):
    pass


def default_team(text):
    """HOCKEY_EQUIPE → the abbreviation; an unknown value stops the server at startup."""
    if not text.strip():
        return "MTL"
    try:
        return team_of(text)
    except UnknownTeam:
        sys.exit(f"hockey: HOCKEY_EQUIPE={text!r} is not a Canadian NHL team")


def simple(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return " ".join(s.replace("-", " ").split())


def team_of(text):
    """« Oilers », « les Leafs », « Montréal », « EDM » → the NHL abbreviation."""
    t = simple(text)
    if not t:
        return DEFAULT
    for abbr, (_, _, alias) in TEAMS.items():
        if t == abbr.lower() or any(a == t or a in t.split() or (" " in a and a in t) for a in alias):
            return abbr
    raise UnknownTeam(text)


def subject(t, capitalized=False):
    s = TEAMS[t][0]
    return s[0].upper() + s[1:] if capitalized else s


def of_team(t):
    """« du Canadien », « des Oilers »."""
    s = TEAMS[t][0]
    return "du " + s[3:] if s.startswith("le ") else "des " + s[4:]


def pl(n, word):
    """« 1 victoire », « 2 victoires »."""
    return f"{n} {word}{'s' if abs(n) > 1 else ''}"


def french_number(x, decimals):
    """« 4,47 »: a decimal comma, the French way."""
    return f"{x:.{decimals}f}".replace(".", ",")


def v(t, singular, plural):
    return plural if TEAMS[t][1] else singular


# --- The NHL API, with a small cache ----------------------------------------

_cache = {}
_lock = threading.Lock()
USER_AGENT = "mcp-servers-hockey (+https://github.com/ludorl82/mcp-servers)"


def nhl(path, ttl):
    """GET on the NHL API; ttl in seconds. urllib follows the 307s of /now."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(path)
        if hit and now - hit[0] < ttl:
            return hit[1]
    req = urllib.request.Request(API + path, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    with _lock:
        if len(_cache) > 300:
            _cache.clear()
        _cache[path] = (now, data)
    return data


def season(t):
    return nhl(f"/club-schedule-season/{t}/now", 60)["games"]


def landing(game):
    """A game's landing page; a finished game no longer changes, so keep it an hour."""
    finished = game.get("gameState") in ("OFF", "FINAL")
    return nhl(f"/gamecenter/{game['id']}/landing", 3600 if finished else 15)


# --- Putting it into words ---------------------------------------------------


def today_eastern():
    """Today's date in Eastern time (the image has no tzdata: daylight saving
    time is computed, from the 2nd Sunday of March to the 1st Sunday of November)."""
    utc = datetime.now(timezone.utc)

    def nth_sunday(month, rank):
        d = date(utc.year, month, 1)
        return d + timedelta(days=(6 - d.weekday()) % 7, weeks=rank - 1)

    dst_start = datetime.combine(nth_sunday(3, 2), datetime.min.time(), timezone.utc) + timedelta(hours=7)
    dst_end = datetime.combine(nth_sunday(11, 1), datetime.min.time(), timezone.utc) + timedelta(hours=6)
    return (utc - timedelta(hours=4 if dst_start <= utc < dst_end else 5)).date()


def local_start(game):
    """The start time, in Eastern time (offset provided by the API)."""
    start = datetime.fromisoformat(game["startTimeUTC"].replace("Z", "+00:00"))
    off = game.get("easternUTCOffset", "-05:00")
    sign = -1 if off.startswith("-") else 1
    h, m = off[1:].split(":")
    return start.astimezone(timezone(sign * timedelta(hours=int(h), minutes=int(m))))


def hour_text(d):
    return f"{d.hour} h" + (f" {d.minute:02d}" if d.minute else "")


def when_text(game):
    d = local_start(game)
    return f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]} à {hour_text(d)}"


def day_text(game):
    d = local_start(game)
    return f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def team_name(team):
    """« les Blackhawks de Chicago » from a team block of the API."""
    if team.get("abbrev") in TEAMS:
        return subject(team["abbrev"])
    common = team.get("commonName") or team.get("name") or {}
    common = common.get("fr") or common.get("default", team.get("abbrev", "?"))
    place = (team.get("placeNameWithPreposition") or {}).get("fr") or ""
    return f"les {common} {place}".strip()


def short_name(team):
    """« les Sharks »: the name without the city, for sentences that are already long."""
    if team.get("abbrev") in TEAMS:
        return subject(team["abbrev"])
    common = team.get("commonName") or team.get("name") or {}
    return "les " + (common.get("fr") or common.get("default", team.get("abbrev", "?")))


def is_home(game, t):
    return game["homeTeam"]["abbrev"] == t


def sides(game, t):
    """(our team, the opponent) from t's point of view."""
    return (game["homeTeam"], game["awayTeam"]) if is_home(game, t) else (game["awayTeam"], game["homeTeam"])


def matchup(game, t, capitalized=False):
    verb = v(t, "reçoit", "reçoivent") if is_home(game, t) else v(t, "visite", "visitent")
    s = f"{subject(t, capitalized)} {verb} {team_name(sides(game, t)[1])}"
    if game.get("gameType") in TYPES:
        s += f" ({TYPES[game['gameType']]})"
    return s


def tv_text(game):
    networks = [b["network"] for b in game.get("tvBroadcasts", []) if b.get("countryCode") == "CA"]
    return f", à {' et '.join(networks)}" if networks else ""


def ending(game):
    f = (game.get("gameOutcome") or {}).get("lastPeriodType") \
        or (game.get("periodDescriptor") or {}).get("periodType")
    return {"OT": " en prolongation", "SO": " en tirs de barrage"}.get(f, "")


def score_line(game, t):
    """« Défaite 4 à 3 en prolongation contre les Sharks de San Jose »."""
    us, them = sides(game, t)
    m, a = us.get("score", 0), them.get("score", 0)
    outcome = "Victoire" if m > a else "Défaite"
    where = "contre" if is_home(game, t) else "chez"
    return f"{outcome} {max(m, a)} à {min(m, a)}{ending(game)} {where} {team_name(them)}"


def period_text(pd):
    t = pd.get("periodType")
    if t == "OT":
        return "en prolongation"
    if t == "SO":
        return "en tirs de barrage"
    n = pd.get("number", 1)
    return f"en {n}{'re' if n == 1 else 'e'} période"


def minutes(mmss):
    """« 07:12 » → « 7 minutes 12 », which reads better aloud."""
    try:
        m, sec = (int(x) for x in mmss.split(":"))
    except ValueError:
        return "un peu de temps"
    if m == 0:
        return f"{sec} secondes"
    return f"{m} minute{'s' if m > 1 else ''}" + (f" {sec}" if sec else "")


def goals(game_data):
    return [b for p in (game_data.get("summary") or {}).get("scoring", []) for b in p.get("goals", [])]


def scorers(game_data, abbr):
    """« Suzuki, 1 but et 1 passe ; Caufield, 1 but » for one team, in order of points."""
    points = {}
    for b in goals(game_data):
        if (b.get("teamAbbrev") or {}).get("default") != abbr:
            continue
        who = (b.get("lastName") or b.get("name") or {}).get("default", "?")
        points.setdefault(who, [0, 0])[0] += 1
        for a in b.get("assists", []):
            assister = (a.get("name") or {}).get("default", "?")
            assister = assister.split(". ", 1)[-1]  # « N. Suzuki » → « Suzuki »
            points.setdefault(assister, [0, 0])[1] += 1
    if not points:
        return ""
    order = sorted(points.items(), key=lambda kv: (-(kv[1][0] + kv[1][1]), -kv[1][0]))

    def points_text(g, a):
        parts = []
        if g:
            parts.append(f"{g} but{'s' if g > 1 else ''}")
        if a:
            parts.append(f"{a} passe{'s' if a > 1 else ''}")
        return " et ".join(parts)

    return " ; ".join(f"{who}, {points_text(g, a)}" for who, (g, a) in order)


def game_points(game_data, t):
    """The scorers of both teams, in one or two sentences."""
    us, them = sides(game_data, t)
    sentences = []
    m = scorers(game_data, us["abbrev"])
    if m:
        sentences.append(f"Points {of_team(t)} : {m}.")
    e = scorers(game_data, them["abbrev"])
    if e:
        sentences.append(f"Pour {short_name(them)} : {e}.")
    return " ".join(sentences)


# --- The tools ---------------------------------------------------------------


def horaire_lnh(equipe_="", nombre=5):
    t = team_of(equipe_)
    nombre = max(1, min(int(nombre), 10))
    upcoming = [g for g in season(t) if g["gameState"] in ("FUT", "PRE")][:nombre]
    if not upcoming:
        return f"Plus aucun match {of_team(t)} à l'horaire cette saison."
    return "\n".join(f"{when_text(g).capitalize()} : {matchup(g, t)}{tv_text(g)}." for g in upcoming)


def resultats_lnh(equipe_="", nombre=5):
    t = team_of(equipe_)
    nombre = max(1, min(int(nombre), 10))
    finished_games = [g for g in season(t) if g["gameState"] in ("OFF", "FINAL")][-nombre:]
    if not finished_games:
        return f"{subject(t, True)} n'{v(t, 'a', 'ont')} encore joué aucun match cette saison."
    lines = []
    for g in reversed(finished_games):
        line = f"{day_text(g).capitalize()} : {score_line(g, t)}."
        try:
            m = scorers(landing(g), t)
            if m:
                line += f" Points : {m}."
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError):
            pass  # the result is still true without its scorers
        lines.append(line)
    return "\n".join(lines)


def match_lnh(equipe_=""):
    """The game in progress if there is one; otherwise tonight's, otherwise the last one and the next one."""
    t = team_of(equipe_)
    games = season(t)
    now = datetime.now(timezone.utc)
    for g in games:
        start = local_start(g)
        if not (now - timedelta(hours=6) <= start <= now + timedelta(hours=18)):
            continue
        live = landing(g)
        state = live.get("gameState")
        if state in ("LIVE", "CRIT"):
            return live_text(live, t)
        if state in ("OFF", "FINAL"):
            return f"Le match est terminé. {score_line(live, t)}. {game_points(live, t)}".strip()
        if state in ("FUT", "PRE"):
            return f"Pas de match en cours. {when_text(g).capitalize()}, {matchup(g, t)}{tv_text(g)}."
    past_games = [g for g in games if g["gameState"] in ("OFF", "FINAL")]
    next_games = [g for g in games if g["gameState"] in ("FUT", "PRE")]
    parts = [f"Pas de match en cours pour {subject(t)}."]
    if past_games:
        parts.append(f"Dernier match, {day_text(past_games[-1])} : {score_line(past_games[-1], t)}.")
    if next_games:
        parts.append(f"Prochain : {when_text(next_games[0])}, {matchup(next_games[0], t)}{tv_text(next_games[0])}.")
    return " ".join(parts)


def live_text(live, t):
    us, them = sides(live, t)
    m, a = us.get("score", 0), them.get("score", 0)
    if m == a:
        state = f"{subject(t, True)} et {team_name(them)} sont à égalité {m} à {a}"
    elif m > a:
        state = f"{subject(t, True)} {v(t, 'mène', 'mènent')} {m} à {a} contre {team_name(them)}"
    else:
        state = f"{subject(t, True)} {v(t, 'tire', 'tirent')} de l'arrière {m} à {a} contre {team_name(them)}"
    pd, clock = live.get("periodDescriptor", {}), live.get("clock", {})
    if clock.get("inIntermission"):
        n = pd.get("number", 1)
        moment = f"pendant l'entracte après la {n}{'re' if n == 1 else 'e'} période"
    elif pd.get("periodType") == "SO":
        moment = "en tirs de barrage"
    else:
        moment = f"{period_text(pd)}, il reste {minutes(clock.get('timeRemaining', ''))}"
    sentences = [f"{state}, {moment}."]
    if "sog" in us and "sog" in them:
        sentences.append(f"Tirs au but : {us['sog']} pour {subject(t)}, {them['sog']} pour {short_name(them)}.")
    all_goals = goals(live)
    if all_goals:
        b = all_goals[-1]
        who = (b.get("name") or {}).get("default", "?")
        goal_team = (b.get("teamAbbrev") or {}).get("default", "")
        sentences.append(f"Dernier but : {who} ({goal_team}), à {minutes(b.get('timeInPeriod', ''))} de la période.")
    points = game_points(live, t)
    if points:
        sentences.append(points)
    return " ".join(sentences)


def classement_lnh(equipe_=""):
    rows = nhl("/standings/now", 600).get("standings", [])
    by_team = {r["teamAbbrev"]["default"]: r for r in rows}
    if simple(equipe_) in ALL_WORDS:
        canadian = sorted((by_team[t] for t in TEAMS if t in by_team),
                          key=lambda r: (-r["points"], r["gamesPlayed"]))
        lines = [f"{subject(r['teamAbbrev']['default'], True)} : {pl(r['points'], 'point')} en {pl(r['gamesPlayed'], 'match')}, "
                 f"{r['divisionSequence']}e de la division {DIVISIONS.get(r['divisionName'], r['divisionName'])}."
                 for r in canadian]
        return "Les équipes canadiennes, de la meilleure à la moins bonne :\n" + "\n".join(lines)
    t = team_of(equipe_)
    me = by_team.get(t)
    if not me:
        return "Le classement n'est pas disponible pour l'instant."
    record = f"{pl(me['wins'], 'victoire')}, {pl(me['losses'], 'défaite')}"
    if me["otLosses"]:
        record += f" et {me['otLosses']} en prolongation"
    sentences = [
        f"{subject(t, True)} {v(t, 'a', 'ont')} {pl(me['points'], 'point')} en {pl(me['gamesPlayed'], 'match')} ({record}).",
        f"{me['divisionSequence']}e de la division {DIVISIONS.get(me['divisionName'], me['divisionName'])}, "
        f"{me['conferenceSequence']}e dans {CONFERENCES.get(me.get('conferenceName'), 'son association')}, "
        f"{me['leagueSequence']}e de la ligue.",
    ]
    if me.get("wildcardSequence"):
        sentences.append(f"{me['wildcardSequence']}e dans la course aux places de quatrième as.")
    return " ".join(sentences)


def _player_name(p):
    return f"{p['firstName']['default']} {p['lastName']['default']}"


def stats_joueurs(equipe_="", joueur="", nombre=5):
    t = team_of(equipe_)
    nombre = max(1, min(int(nombre), 15))
    data = nhl(f"/club-stats/{t}/now", 600)
    skaters, goalies = data.get("skaters", []), data.get("goalies", [])
    if joueur.strip():
        wanted = simple(joueur)
        found = [p for p in skaters + goalies
                 if wanted in simple(_player_name(p)) or simple(p["lastName"]["default"]) in wanted.split()]
        if not found:
            return f"Je ne trouve pas « {joueur} » chez {subject(t)} cette saison."
        return "\n".join(player_line(p) for p in found[:3])
    leaders = sorted(skaters, key=lambda p: (-p["points"], -p["goals"]))[:nombre]
    lines = [f"Meilleurs pointeurs {of_team(t)} cette saison :"] + [player_line(p) for p in leaders]
    if goalies:
        g = max(goalies, key=lambda p: p.get("gamesStarted", p["gamesPlayed"]))
        lines.append("Gardien le plus utilisé : " + player_line(g))
    return "\n".join(lines)


def player_line(p):
    name = _player_name(p)
    if "savePercentage" in p:
        record = f"{pl(p['wins'], 'victoire')}, {pl(p['losses'], 'défaite')}"
        if p.get("overtimeLosses"):
            record += f" et {p['overtimeLosses']} en prolongation"
        return (f"{name}, gardien : {pl(p['gamesPlayed'], 'match')}, {record}, moyenne de "
                f"{french_number(p['goalsAgainstAverage'], 2)} buts alloués, taux d'arrêts de "
                f"{french_number(p['savePercentage'] * 100, 1)} %"
                + (f", {p['shutouts']} blanchissage{'s' if p['shutouts'] > 1 else ''}" if p.get("shutouts") else "")
                + ".")
    pm = p.get("plusMinus", 0)
    return (f"{name}, {POSITIONS.get(p.get('positionCode'), 'joueur')} : {pl(p['goals'], 'but')}, "
            f"{pl(p['assists'], 'passe')}, {pl(p['points'], 'point')} en {pl(p['gamesPlayed'], 'match')}, différentiel "
            f"{'plus ' if pm > 0 else 'moins ' if pm < 0 else ''}{abs(pm)}.")


def equipes_canadiennes(jour_=""):
    """All the Canadian teams' games on one day: aujourd'hui, hier, demain or AAAA-MM-JJ."""
    # The Eastern day, NOT currentDate from /score/now: the NHL's "hockey day"
    # only rolls over late in the morning. At 7 a.m. on October 22, /score/now
    # still said the 21st: "aujourd'hui" returned last night's game, and
    # "hier" the one from the night before.
    base = today_eastern()
    j = simple(jour_)
    target = {"": base, "aujourd'hui": base, "aujourdhui": base, "ce soir": base,
              "hier": base - timedelta(days=1), "hier soir": base - timedelta(days=1),
              "demain": base + timedelta(days=1)}.get(j)
    if target is None:
        try:
            target = date.fromisoformat(j)
        except ValueError:
            return f"Je ne comprends pas le jour « {jour_} » : dis aujourd'hui, hier, demain ou une date AAAA-MM-JJ."
    data = nhl(f"/score/{target.isoformat()}", 30 if target == base else 60 if target > base else 3600)
    title = {base: "Aujourd'hui", base - timedelta(days=1): "Hier",
             base + timedelta(days=1): "Demain"}.get(target, f"Le {target.day} {MONTHS[target.month - 1]}")
    lines = []
    for g in data.get("games", []):
        canadian_abbrevs = [x for x in (g["homeTeam"]["abbrev"], g["awayTeam"]["abbrev"]) if x in TEAMS]
        if not canadian_abbrevs:
            continue
        t = canadian_abbrevs[0]  # two Canadian teams: the home team's point of view
        us, them = sides(g, t)
        state = g.get("gameState")
        if state in ("FUT", "PRE"):
            lines.append(f"{hour_text(local_start(g))} : {matchup(g, t)}{tv_text(g)}.")
        elif state in ("LIVE", "CRIT"):
            m, a = us.get("score", 0), them.get("score", 0)
            lines.append(f"En cours : {subject(t)} {m}, {short_name(them)} {a}, {period_text(g.get('periodDescriptor', {}))}.")
        else:
            m, a = us.get("score", 0), them.get("score", 0)
            verb = v(t, "l'emporte", "l'emportent") if m > a else v(t, "s'incline", "s'inclinent")
            lines.append(f"Terminé : {subject(t)} {verb} {max(m, a) if m > a else m} à "
                         f"{min(m, a) if m > a else a}{ending(g)} contre {short_name(them)}.")
    if not lines:
        return f"{title}, aucune équipe canadienne ne joue."
    return f"{title}, les équipes canadiennes :\n" + "\n".join(lines)


DEFAULT = default_team(os.environ.get("HOCKEY_EQUIPE", ""))
TEAM_PARAM = {"type": "string",
              "description": "Une équipe canadienne : Canadien, Maple Leafs, Sénateurs, Jets, Flames, Oilers ou "
                         f"Canucks (le nom ou la ville). Vide = {FULL_NAMES[DEFAULT]}."}
COUNT_PARAM = {"type": "integer", "minimum": 1, "maximum": 10, "default": 5,
               "description": "Combien de matchs (1 à 10)."}
TOOLS = {
    "match_lnh": (match_lnh, {
        "description": "Le match d'une équipe canadienne de la LNH en ce moment : pointage en direct, période, "
                       "temps restant, tirs, qui a marqué et qui a obtenu des passes. S'il n'y a pas de match "
                       "en cours, le dernier résultat et le prochain match. Pour « c'est quoi le score ? ».",
        "inputSchema": {"type": "object", "properties": {"equipe": TEAM_PARAM}},
    }),
    "horaire_lnh": (horaire_lnh, {
        "description": "Les prochains matchs d'une équipe canadienne de la LNH : date, heure de l'Est, "
                       "adversaire, domicile ou visite, chaîne de télé canadienne.",
        "inputSchema": {"type": "object", "properties": {"equipe": TEAM_PARAM, "nombre": COUNT_PARAM}},
    }),
    "resultats_lnh": (resultats_lnh, {
        "description": "Les derniers résultats d'une équipe canadienne de la LNH, du plus récent au plus "
                       "ancien, avec les joueurs de l'équipe qui ont obtenu des points dans chaque match.",
        "inputSchema": {"type": "object", "properties": {"equipe": TEAM_PARAM, "nombre": COUNT_PARAM}},
    }),
    "classement_lnh": (classement_lnh, {
        "description": "Le classement d'une équipe canadienne : points, fiche, rangs dans la division, "
                       "l'association et la ligue. Avec equipe = « toutes », les sept équipes canadiennes "
                       "de la meilleure à la moins bonne.",
        "inputSchema": {"type": "object", "properties": {"equipe": TEAM_PARAM}},
    }),
    "stats_joueurs": (stats_joueurs, {
        "description": "Les statistiques de la saison des joueurs d'une équipe canadienne : buts, passes, "
                       "points, différentiel ; pour les gardiens, victoires, moyenne et taux d'arrêts. Sans "
                       "joueur nommé, les meilleurs pointeurs et le gardien numéro un.",
        "inputSchema": {"type": "object", "properties": {
            "equipe": TEAM_PARAM,
            "joueur": {"type": "string", "description": "Nom (ou nom de famille) d'un joueur, facultatif."},
            "nombre": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5,
                       "description": "Combien de meilleurs pointeurs (1 à 15)."},
        }},
    }),
    "equipes_canadiennes": (equipes_canadiennes, {
        "description": "Tous les matchs des équipes canadiennes d'une journée, avec l'heure ou le pointage : "
                       "« Qui joue ce soir ? », « Comment ont fait les équipes canadiennes hier ? ».",
        "inputSchema": {"type": "object", "properties": {
            "jour": {"type": "string", "description": "aujourd'hui (défaut), hier, demain, ou une date AAAA-MM-JJ."},
        }},
    }),
}
for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": True}
# The argument names in the schema (equipe, jour) differ from the Python
# parameter names (equipe_, jour_); this maps one to the other.
RENAMES = {"equipe": "equipe_", "jour": "jour_"}

INSTRUCTIONS = ("Les sept équipes canadiennes de la LNH : horaire, pointage en direct avec les marqueurs, "
                f"résultats, classement et statistiques des joueurs. {FULL_NAMES[DEFAULT][0].upper()}"
                f"{FULL_NAMES[DEFAULT][1:]} par défaut. "
                "Les réponses sont déjà en phrases courtes, prêtes à lire à voix haute.")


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
            "serverInfo": {"name": "hockey", "title": "Hockey canadien", "version": "2.0.0"},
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
        args = accepted_arguments(tool[0], params.get("arguments"), RENAMES)
        if args is None:
            return err(-32602, "Arguments invalides : un objet JSON est attendu.")
        try:
            text, is_error = tool[0](**args), False
        except TypeError as e:
            return err(-32602, f"Arguments invalides : {e}")
        except UnknownTeam as e:
            text, is_error = (f"« {e} » n'est pas une équipe canadienne de la LNH. Je connais le Canadien, "
                              "les Maple Leafs, les Sénateurs, les Jets, les Flames, les Oilers et les Canucks."), True
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as e:
            print(f"hockey: {params.get('name')} failed: {e!r}", file=sys.stderr, flush=True)
            text, is_error = "Le site de la LNH ne répond pas en ce moment ; réessaie dans une minute.", True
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
    server_version = "hockey-mcp/2.0"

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

    def do_HEAD(self):
        # Gemini probes /mcp with HEAD after tools/list; an empty 200 rather than the library's 501 (trial, hockey only).
        self._send(200 if self.path.startswith("/mcp") else 404)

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
        # One line per request, without the client's address (behind a proxy, it is the proxy's anyway).
        notes = " ".join(f"{k}={v}" for k, v in getattr(self, "notes", {}).items())
        print(f"hockey: {self.command} {self.path.split("?")[0]} {args[1] if len(args) > 1 else ''} {notes}".rstrip(),
              file=sys.stderr, flush=True)


if __name__ == "__main__":
    print(f"hockey: listening on {HOST or '*'}:{PORT} (default team {DEFAULT})", file=sys.stderr, flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
