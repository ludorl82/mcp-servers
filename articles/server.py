#!/usr/bin/env python3
"""MCP server "articles": the labodeludo.dev articles, Bob's and Ludo's.

Search the articles, read one, list the latest ones, for a question like
"Bob a-tu déjà écrit sur le vMotion ?". The blog's two authors are Bob, the
lab's robot, and Ludo.

NOTHING IS INDEXED HERE. The site already publishes what is needed, and the
server re-reads it every hour:
- /bob-vectors.json: the articles cut into chunks of about 1200 characters,
  each with its bge-m3 vector, normalised then quantised to int8 (the site's
  scripts/build-bob-vectors.mjs). It is the site chat's index;
- /search-index.json: title, date, description and tags of every article.
  The "bob" or "ludo" tag gives the author.
Only the QUESTION is embedded live, by a server that serves the same model
as the one that embedded the index (Ollama, or any OpenAI-compatible server
such as llama-server). If it does not answer, the search falls back on the
question's words, and the answer says so: a search that silently loses its
excerpts would look like it works.

The ranking reuses the settings measured for the site's chat: one language at
a time, absolute floor 0.45, gap 0.06 from the best, at most three chunks per
article, short gaps between two kept chunks filled in, the technical summary
of the first two articles added. Every excerpt carries its author and its
date: Ludo's "I" is not Bob's, and an article describes the lab as of its
date, not today.

Configuration, through environment variables:
- ARTICLES_SITE: the site to re-read. Default: https://labodeludo.dev.
- ARTICLES_EMBED: the address that embeds the question: Ollama's /api/embed
  or the /v1/embeddings of an OpenAI-compatible server (llama-server,
  Ollama); both response shapes are read. Default: http://localhost:11434/api/embed.
- ARTICLES_MODELE: the embedding model; the SAME one as the index's.
  Default: bge-m3.
- HOST, PORT: the listen address. Default: all interfaces, port 8080.
Another site can use it if it publishes the two files in the same format;
the tool descriptions, though, name labodeludo.dev.

Transport, like hockey: stateless MCP "Streamable HTTP", plain JSON
response, standard library only.
"""
import base64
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
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE = os.environ.get("ARTICLES_SITE", "https://labodeludo.dev").rstrip("/")
EMBED = os.environ.get("ARTICLES_EMBED", "http://localhost:11434/api/embed")
MODEL = os.environ.get("ARTICLES_MODELE", "bge-m3")
REFRESH_S = 3600
HOST = os.environ.get("HOST", "")
PORT = int(os.environ.get("PORT", "8080"))
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 64 * 1024

# The site chat's settings, measured on its questions.
FLOOR = 0.45
GAP = 0.06
PER_ARTICLE = 3
MAX_FILLED = 2
MAX_SUMMARIES = 2
SUMMARY_RE = re.compile(r"^\s*>?\s*\*\*(?:Résumé technique|Technical summary)\*\*", re.I)
MAX_READ_CHARS = 20000

# --- The corpus, re-read from the site --------------------------------------------

_corpus = None
_loaded_at = 0.0
_lock = threading.Lock()


def fetch_json(path):
    req = urllib.request.Request(SITE + path, headers={"User-Agent": "mcp-servers-articles (+https://github.com/ludorl82/mcp-servers)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def load_corpus():
    vectors_file, index = fetch_json("/bob-vectors.json"), fetch_json("/search-index.json")
    articles = {}
    for e in index["entries"]:
        if e.get("kind") != "article":
            continue
        tags = [t.lower() for t in e.get("tags", ())]
        e["author"] = "Bob" if "bob" in tags else "Ludo" if "ludo" in tags else ""
        articles[(e["lang"], e["slug"])] = e
    chunks = []
    for c in vectors_file["chunks"]:
        c["i"] = int(c["i"])
        c["v"] = [b - 256 if b > 127 else b for b in base64.b64decode(c.pop("v"))]
        chunks.append(c)
    # One article per language, its chunks in text order.
    by_article = defaultdict(list)
    for n, c in enumerate(chunks):
        by_article[(c["lang"], c["slug"])].append(n)
    for ns in by_article.values():
        ns.sort(key=lambda n: chunks[n]["i"])
    return {"chunks": chunks, "articles": articles, "by_article": by_article,
            "generated": vectors_file.get("generated", "")}


def corpus():
    global _corpus, _loaded_at
    with _lock:
        if _corpus is None or time.monotonic() - _loaded_at > REFRESH_S:
            try:
                _corpus = load_corpus()
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
                # The site does not answer: keep the last copy, if there is one.
                print(f"articles: reload failed: {e!r}", file=sys.stderr, flush=True)
                if _corpus is None:
                    raise
            _loaded_at = time.monotonic()
        return _corpus


def embed(text):
    body = json.dumps({"model": MODEL, "input": [text]}).encode()
    req = urllib.request.Request(EMBED, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        resp = json.load(r)
    # Ollama /api/embed: {"embeddings": [[...]]};
    # OpenAI /v1/embeddings: {"data": [{"index": 0, "embedding": [...]}]}.
    v = resp["embeddings"][0] if "embeddings" in resp else resp["data"][0]["embedding"]
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


# --- Putting it into words ------------------------------------------------------


def simple(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


EN_WORDS = re.compile(r"\b(the|and|you|is|are|what|how|why|did|does|do|have|has|your|about|with|which|when)\b")
FR_WORDS = re.compile(r"\b(le|la|les|un|une|des|est|que|qui|pour|dans|avec|quoi|comment|pourquoi|tu|ton|ta|tes|sur)\b")


def detect_lang(text, lang):
    lang = simple(lang)[:2]
    if lang in ("fr", "en"):
        return lang
    t = str(text).lower()
    return "en" if len(EN_WORDS.findall(t)) > len(FR_WORDS.findall(t)) else "fr"


def link(item):
    return SITE + (item.get("url") or item.get("href"))


def author_of(data, lang, slug):
    e = data["articles"].get((lang, slug)) or data["articles"].get(("fr", slug), {})
    return e.get("author") or "?"


def header_line(data, lang, slug, c):
    by_word = "by" if lang == "en" else "par"
    return f"« {c['title']} », {by_word} {author_of(data, lang, slug)}, {c['date']} — {link(c)}"


def join_chunks(data, ns):
    """An article's chunks, in order, as one text.

    The site's chunking (chunk() in build-bob-vectors.mjs) carries the last
    paragraph of a chunk, if it is under 400 characters, over to the start of
    the next one: an idea cut at the seam can still be found on both sides.
    Joined as is, those paragraphs came out twice, often a section title, and
    Claude saw duplicated sections. The carry-over is removed between two
    consecutive chunks; elsewhere, "[…]" marks the jump.
    """
    pieces, prev = [], None
    for n in ns:
        c = data["chunks"][n]
        text = c["text"].strip()
        if prev is not None and c["i"] == prev["i"] + 1:
            carry = prev["text"].strip().split("\n\n")[-1]
            if len(carry) < 400 and text.startswith(carry + "\n\n"):
                text = text[len(carry) + 2:]
            pieces.append("\n\n" + text)
        else:
            pieces.append(("\n[…]\n" if prev is not None else "") + text)
        prev = c
    return "".join(pieces)


# --- The search -------------------------------------------------------------------


def rank_by_vectors(data, lang, q):
    scores = []
    for n, c in enumerate(data["chunks"]):
        if c["lang"] == lang:
            scores.append((sum(a * b for a, b in zip(q, c["v"])) / 127, n))
    scores.sort(reverse=True)
    return scores


def rank_by_words(data, lang, question):
    words = [m for m in simple(question).split() if len(m) > 3]
    scores = []
    for n, c in enumerate(data["chunks"]):
        if c["lang"] != lang:
            continue
        text = simple(c["title"] + " " + c["text"])
        s = sum(text.count(m) for m in words)
        if s:
            scores.append((s, n))
    scores.sort(reverse=True)
    return scores


def select(data, lang, scores, count, used_vectors):
    if not scores or (used_vectors and scores[0][0] < FLOOR):
        return []
    threshold = scores[0][0] - GAP if used_vectors else 0
    taken, per_slug = [], defaultdict(int)
    for score, n in scores:
        if len(taken) >= count or score < threshold:
            break
        slug = data["chunks"][n]["slug"]
        if per_slug[slug] >= PER_ARTICLE:
            continue
        per_slug[slug] += 1
        taken.append(n)
    order = list(dict.fromkeys(data["chunks"][n]["slug"] for n in taken))
    # Short gaps between two kept chunks of the same article: the hinge of an
    # argument often falls between the two.
    filled = 0
    for slug in order:
        ranks = sorted(data["chunks"][n]["i"] for n in taken if data["chunks"][n]["slug"] == slug)
        by_index = {data["chunks"][n]["i"]: n for n in data["by_article"][(lang, slug)]}
        for a, b in zip(ranks, ranks[1:]):
            if b - a <= 3:
                for i in range(a + 1, b):
                    if filled < MAX_FILLED and i in by_index and by_index[i] not in taken:
                        taken.append(by_index[i])
                        filled += 1
    # The technical summary of the first two articles: written to be read out of context.
    for slug in order[:MAX_SUMMARIES]:
        article_chunks = data["by_article"][(lang, slug)]
        if article_chunks and article_chunks[0] not in taken and SUMMARY_RE.match(data["chunks"][article_chunks[0]]["text"]):
            taken.append(article_chunks[0])
    return [(slug, sorted((n for n in taken if data["chunks"][n]["slug"] == slug),
                          key=lambda n: data["chunks"][n]["i"])) for slug in order]


def chercher_articles(question="", langue="", nombre=5):
    question = str(question or "").strip()
    if not question:
        return "De quoi veux-tu que je cherche dans les articles ?"
    nombre = max(1, min(int(nombre), 8))
    data = corpus()
    langue = detect_lang(question, langue)
    note = ""
    try:
        scores, used_vectors = rank_by_vectors(data, langue, embed(question)), True
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError) as e:
        print(f"articles: embed failed: {e!r}", file=sys.stderr, flush=True)
        scores, used_vectors = rank_by_words(data, langue, question), False
        note = ("(Recherche par mots seulement : le modèle de recherche sémantique ne répond pas en ce "
                "moment, les résultats peuvent rater un article qui dit la même chose autrement.)\n")
    selected = select(data, langue, scores, nombre, used_vectors)
    if not selected:
        return note + "Aucun article ne traite vraiment de ça."
    blocks = [note + "Extraits d'articles du blogue, les plus proches de la question en premier. Chacun est "
              "daté : il décrit le labo à la date de l'article, pas forcément aujourd'hui. Le « je » d'un "
              "extrait est celui de son auteur."]
    for slug, ns in selected:
        c = data["chunks"][ns[0]]
        blocks.append(header_line(data, langue, slug, c) + "\n" +
                      join_chunks(data, ns))
    return "\n\n".join(blocks)


def lire_article(article="", langue="fr"):
    wanted = simple(article)
    if not wanted:
        return "Quel article ? Donne son titre, une partie du titre ou son lien."
    data = corpus()
    langue = "en" if simple(langue)[:2] == "en" else "fr"
    # A link or a slug as is.
    last_part = str(article).strip().rstrip("/").split("/")[-1]
    if (langue, last_part) in data["by_article"]:
        wanted = simple(last_part)
    best_slugs, best_score = [], 0
    words = [m for m in wanted.split() if len(m) > 2] or wanted.split()
    for (l, slug), ns in data["by_article"].items():
        if l != langue:
            continue
        if slug == last_part:
            best_slugs, best_score = [slug], len(words)
            break
        title = simple(data["chunks"][ns[0]]["title"]) + " " + simple(slug)
        s = sum(m in title for m in words)
        if s > best_score:
            best_slugs, best_score = [slug], s
        elif s == best_score and s:
            best_slugs.append(slug)
    if not best_slugs or best_score < max(1, len(words) // 2):
        return f"Je ne trouve pas d'article qui ressemble à « {article} ». chercher_articles cherche dans le texte."
    if len(best_slugs) > 1:
        titles = "; ".join(f"« {data['chunks'][data['by_article'][(langue, s)][0]]['title']} »"
                           for s in best_slugs[:5])
        return f"Plusieurs articles correspondent : {titles}. Lequel ?"
    slug = best_slugs[0]
    ns = data["by_article"][(langue, slug)]
    text = join_chunks(data, ns)
    more = ""
    if len(text) > MAX_READ_CHARS:
        text = text[:MAX_READ_CHARS].rsplit("\n", 1)[0]
        more = f"\n\n[…] Article coupé à {MAX_READ_CHARS} caractères ; la suite est sur le site."
    return header_line(data, langue, slug, data["chunks"][ns[0]]) + "\n\n" + text + more


def articles_recents(auteur="", nombre=5, langue="fr"):
    nombre = max(1, min(int(nombre), 20))
    data = corpus()
    langue = "en" if simple(langue)[:2] == "en" else "fr"
    who = simple(auteur)
    who = "Bob" if "bob" in who else "Ludo" if "ludo" in who or "ludovic" in who else ""
    entries = sorted((e for (l, _), e in data["articles"].items()
                      if l == langue and (not who or e["author"] == who)),
                     key=lambda e: e["date"], reverse=True)[:nombre]
    if not entries:
        return "Aucun article trouvé."
    by_word = "by" if langue == "en" else "par"
    return "\n".join(f"{e['date']} — « {e['title']} », {by_word} {e['author']} : {e['desc']} {link(e)}" for e in entries)


TOOLS = {
    "chercher_articles": (chercher_articles, {
        "description": "Cherche dans les articles du blogue labodeludo.dev (ceux de Bob et ceux de Ludo) les "
                       "passages qui répondent à une question, par le sens et pas seulement par les mots. Pour "
                       "« Bob, as-tu écrit sur… ? », « comment Ludo a-t-il réglé… ? », « qu'est-ce que l'article "
                       "dit de… ? ». Rend des extraits avec le titre, l'auteur, la date et le lien.",
        "inputSchema": {"type": "object", "required": ["question"], "properties": {
            "question": {"type": "string", "description": "La question ou le sujet, en phrase complète."},
            "langue": {"type": "string", "description": "« fr » ou « en » : la langue des articles. Vide = "
                                                        "celle de la question."},
            "nombre": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5,
                       "description": "Combien d'extraits au plus."},
        }},
    }),
    "lire_article": (lire_article, {
        "description": "Le texte d'un article du blogue, par son titre, une partie du titre ou son lien. Pour "
                       "« lis-moi l'article sur… », ou pour aller plus loin après chercher_articles.",
        "inputSchema": {"type": "object", "required": ["article"], "properties": {
            "article": {"type": "string", "description": "Titre, mots du titre, slug ou lien de l'article."},
            "langue": {"type": "string", "description": "« fr » (défaut) ou « en »."},
        }},
    }),
    "articles_recents": (articles_recents, {
        "description": "Les derniers articles parus sur le blogue, avec date, auteur, résumé et lien. Pour « c'est "
                       "quoi ton dernier article, Bob ? », « qu'est-ce que Ludo a publié dernièrement ? ».",
        "inputSchema": {"type": "object", "properties": {
            "auteur": {"type": "string", "description": "« Bob », « Ludo », ou vide pour les deux."},
            "nombre": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            "langue": {"type": "string", "description": "« fr » (défaut) ou « en »."},
        }},
    }),
}
for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": True}

INSTRUCTIONS = ("Les articles du blogue labodeludo.dev, le labo de Ludo : chercher un passage, lire un article, "
                "lister les derniers parus. Deux auteurs : Bob, le robot du labo, et Ludo. Un article décrit le "
                "labo à sa date ; ce n'est pas forcément l'état actuel.")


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
            "serverInfo": {"name": "articles", "title": "Articles du labo", "version": "1.0.0"},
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
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError, IndexError) as e:
            print(f"articles: {params.get('name')} failed: {e!r}", file=sys.stderr, flush=True)
            text, is_error = "Le site ne répond pas en ce moment ; réessaie dans une minute.", True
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
    server_version = "articles-mcp/1.0"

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
        # One line per request, without the client's address or the question.
        notes = " ".join(f"{k}={v}" for k, v in getattr(self, "notes", {}).items())
        print(f"articles: {self.command} {self.path.split("?")[0]} {args[1] if len(args) > 1 else ''} {notes}".rstrip(),
              file=sys.stderr, flush=True)


def preload():
    # The corpus loads at startup, not at the first question asked aloud.
    try:
        d = corpus()
        print(f"articles: corpus {len(d['chunks'])} chunks, {len(d['articles'])} articles "
              f"(index of {d['generated']})", file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001 — the next call retries
        print(f"articles: preload failed: {e!r}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    print(f"articles: listening on {HOST or '*'}:{PORT}", file=sys.stderr, flush=True)
    threading.Thread(target=preload, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
