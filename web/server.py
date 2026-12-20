#!/usr/bin/env python3
"""MCP server "web": read a web page, and say where it really leads.

One tool, `lire_page`: it fetches an address, follows the redirects and
returns the readable text of the landing page. The redirects come FIRST in
the answer, with every hop and the final address, and a sentence says so
when the site changes. That is the server's reason to exist: a search index
can show an old copy of a site that, in reality, has been sending visitors
elsewhere for years; read live, the redirect is plain to see.

Followed, and named as such:
- HTTP redirects (301, 302, 303, 307, 308);
- the <meta http-equiv="refresh"> tag, if it fires in less than 30 s.
A JavaScript redirect (window.location…) is NOT executed: the answer reports
that there is one, and where to if the address is written out in clear.

A SERVER THAT FETCHES ANY ADDRESS IS A PROXY. It must never have a public
address without authentication in front of it. It refuses on its own
anything that is not the Internet: private, local, link-local
(169.254.169.254, a cloud's metadata), CGNAT, multicast and reserved
addresses. Every hop is checked, and the connection is made to the checked
IP address, not to a name resolved a second time (a DNS that would change its
answer between the two does not get through). Ports 80 and 443 only. In
Kubernetes, an egress NetworkPolicy does the same thing a second time.

Limits: 10 hops, 15 s per request and 40 s in total, at most 3 MB read; 8000
characters of text returned by default, and `debut` to read on.

Configuration, through environment variables:
- HOST, PORT: the listen address. Default: all interfaces, port 8080.

Transport, like hockey: stateless MCP "Streamable HTTP", plain JSON
response, standard library only.
"""
import inspect
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import zlib
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("HOST", "")
PORT = int(os.environ.get("PORT", "8080"))
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 64 * 1024
USER_AGENT = "mcp-servers-web/1.0 (+https://github.com/ludorl82/mcp-servers)"

MAX_HOPS = 10
TIMEOUT_S = 15
TOTAL_TIMEOUT_S = 40
MAX_READ = 3 * 1024 * 1024
PORTS = {"http": 80, "https": 443}
REFRESH_MAX_S = 30
DEFAULT_CHARS = 8000
MAX_CHARS = 30000

STATUS_TEXT = {
    200: "OK", 203: "OK (copie)", 204: "page vide",
    301: "déplacée pour de bon", 302: "déplacée pour l'instant", 303: "voir ailleurs",
    307: "déplacée pour l'instant", 308: "déplacée pour de bon",
    400: "requête refusée", 401: "connexion exigée", 403: "accès refusé", 404: "introuvable",
    410: "retirée pour de bon", 429: "trop de requêtes", 451: "retirée pour raison légale",
    500: "erreur du serveur", 502: "passerelle en erreur", 503: "service indisponible",
    504: "passerelle sans réponse", 999: "refus anti-robot (LinkedIn)",
}


class Refusal(Exception):
    """The address will not be read; the message says why, ready to be repeated."""


# --- The address: normalise it, check it ---------------------------------------


def normalise(url):
    """A typed or dictated address → (scheme, host, port, path+query, full address)."""
    url = (url or "").strip()
    if not url:
        raise Refusal("Il faut une adresse, comme « exemple.com » ou « https://exemple.com/page ».")
    if "://" not in url:
        url = "https://" + url.lstrip("/")
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    if scheme not in PORTS:
        raise Refusal(f"Je ne lis que des adresses web (http ou https), pas « {scheme}: ».")
    if p.username or p.password:
        raise Refusal("L'adresse contient un identifiant ou un mot de passe ; je ne l'envoie pas.")
    host = (p.hostname or "").rstrip(".")
    if not host:
        raise Refusal(f"Je ne trouve pas de nom de site dans « {url} ».")
    try:
        port = p.port or PORTS[scheme]
    except ValueError:
        raise Refusal(f"Le port de « {url} » n'est pas un nombre.")
    if port not in PORTS.values():
        raise Refusal(f"Je ne lis que les ports web habituels (80 et 443), pas le port {port}.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise Refusal(f"Le nom de site « {host} » n'est pas valide.")
    path = urllib.parse.quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(p.query, safe="=&%:@!$'()*+,;/?-._~") if p.query else ""
    target = path + ("?" + query if query else "")
    name = f"[{host}]" if ":" in host else host
    full_url = f"{scheme}://{name}{'' if port == PORTS[scheme] else ':' + str(port)}{target}"
    return scheme, host, port, target, full_url


def is_public(ip):
    """An address reachable on the Internet? (not private, local, CGNAT, reserved…)"""
    ip = ipaddress.ip_address(ip)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def resolve(host, port):
    """The name → a public IP address to connect to. Refused if even one of them is not public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise Refusal(f"Le nom « {host} » n'existe pas (le DNS ne le connaît pas).")
    ips = list(dict.fromkeys(i[4][0].split("%")[0] for i in infos))
    private_ips = [ip for ip in ips if not is_public(ip)]
    if private_ips:
        # Every address must be public: a name that mixes in a private one is
        # either a configuration mistake or an attempt.
        raise Refusal(f"« {host} » mène à une adresse qui n'est pas sur Internet ({private_ips[0]}) ; "
                      "je ne lis que des pages publiques.")
    # IPv4 first: a container rarely has an IPv6 route.
    return sorted(ips, key=lambda ip: ":" in ip)[0]


def check_host(host, port):
    """Entry point of the check; the tests replace it to target 127.0.0.1."""
    return resolve(host, port)


# --- The request: one hop at a time ---------------------------------------------


def fetch_once(scheme, host, port, target):
    """A GET without following redirects → (status, headers, body, truncated)."""
    ip = check_host(host, port)
    conn_class = HTTPSConnection if scheme == "https" else HTTPConnection
    conn = conn_class(host, port, timeout=TIMEOUT_S)
    # Connect to the checked IP, not to the name: otherwise the name would be
    # resolved a second time, and could then give something else. The name is
    # still the one in the Host header and the certificate (SNI), checked as usual.
    conn._create_connection = lambda _address, *a, **k: socket.create_connection((ip, port), *a, **k)
    try:
        conn.request("GET", target, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            "Accept-Language": "fr-CA,fr;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        })
        resp = conn.getresponse()
        body = resp.read(MAX_READ + 1)
        return resp.status, resp.headers, body[:MAX_READ], len(body) > MAX_READ
    finally:
        conn.close()


def decompress_body(body, encoding):
    encoding = (encoding or "").lower().strip()
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return body
    d = zlib.decompressobj(zlib.MAX_WBITS | 32 if "gzip" in encoding else zlib.MAX_WBITS)
    try:
        return d.decompress(body, MAX_READ)
    except zlib.error:
        if encoding == "deflate":   # "raw" deflate, without a zlib header
            return zlib.decompressobj(-zlib.MAX_WBITS).decompress(body, MAX_READ)
        raise


def charset_of(headers, body):
    m = re.search(r"charset=[\"']?([\w.:-]+)", headers.get("Content-Type") or "", re.I)
    if not m:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w.:-]+)", body[:4096], re.I)
    name = m.group(1) if m else "utf-8"
    name = name.decode("ascii", "replace") if isinstance(name, bytes) else name
    try:
        "".encode(name)
        return name
    except LookupError:
        return "utf-8"


# --- The page's text ---------------------------------------------------------------

SKIPPED_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "object", "canvas", "select", "button"}
BOILERPLATE_TAGS = {"nav", "header", "footer", "aside", "form"}
BOILERPLATE_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "menu", "menubar", "dialog"}
# A modern page's menus are often <div>s: their class or id gives them away.
BOILERPLATE_CLASSES = re.compile(r"(?:^|[\s_-])(?:menu|nav|navbar|navigation|sidebar|dropdown|toc|breadcrumbs?|"
                                 r"cookies?|consent|banner|footer|header|share|social|skip)(?:$|[\s_-])", re.I)
BLOCK_TAGS = {"p", "div", "section", "article", "main", "br", "li", "ul", "ol", "tr", "table", "blockquote",
              "pre", "dd", "dt", "dl", "figure", "figcaption", "address", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
              "nav", "header", "footer", "aside", "form", "details", "summary"}
# Between two of these tags, compact HTML often has no space at all ("Labo2026-10-27ludo").
SPACED_TAGS = {"a", "span", "time", "small", "label", "td", "th", "img", "abbr", "cite", "code"}
VOID_TAGS = {"br", "hr", "img", "meta", "link", "input", "source", "wbr", "area", "base", "col", "embed", "track"}


class PageReader(HTMLParser):
    """A page's text, in three layers: everything, without the boilerplate
    (menus, footer…), and what is inside <main> or <article>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.in_title, self.title_seen = "", False, False
        self.stack = []
        self.pieces = []   # (text, boilerplate?, main?)
        self.refresh = self.canonical = self.lang = ""

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang", "")
        elif tag == "title" and not self.title_seen and not self._inside("svg"):
            self.in_title = True
        elif tag == "meta" and a.get("http-equiv", "").lower() == "refresh" and not self.refresh:
            self.refresh = a.get("content", "")
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split() and not self.canonical:
            self.canonical = a.get("href", "")
        if tag in BLOCK_TAGS:
            self.pieces.append(("\n", False, False))
        if tag in ("h1", "h2", "h3"):
            self.pieces.append(("\n", False, False))
        if tag in SPACED_TAGS:
            self.pieces.append((" ", *self._state()))
        if tag == "li":
            self.pieces.append(("• ", *self._state()))
        if tag not in VOID_TAGS:
            boilerplate = (tag in BOILERPLATE_TAGS or a.get("role", "").lower() in BOILERPLATE_ROLES
                           or a.get("aria-hidden") == "true" or "hidden" in a
                           or tag not in ("html", "body", "main", "article")
                           and bool(BOILERPLATE_CLASSES.search(a.get("class", "") + " " + a.get("id", ""))))
            self.stack.append((tag, boilerplate))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "title" and self.in_title:
            self.in_title, self.title_seen = False, True
        if tag in SPACED_TAGS:
            self.pieces.append((" ", *self._state()))
        if self._inside(tag):
            # Close up to the matching open tag: real-world HTML forgets some.
            while self.stack and self.stack.pop()[0] != tag:
                pass
        if tag in BLOCK_TAGS:
            self.pieces.append(("\n", False, False))

    def _inside(self, *tags):
        return any(t in tags for t, _ in self.stack)

    def _state(self):
        return any(boiler for _, boiler in self.stack), self._inside("main", "article")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self._inside("head", *SKIPPED_TAGS):
            return
        self.pieces.append((data, *self._state()))

    def text(self, keep):
        raw = "".join(t for t, boilerplate, main_text in self.pieces if t == "\n" or keep(boilerplate, main_text))
        # One line per block, no empty lines: the character limit goes to the text.
        lines = (re.sub(r"\s+", " ", l).strip() for l in raw.split("\n"))
        return "\n".join(l for l in lines if l and l != "•")

    def readable(self):
        """The heart of the page (<main>, <article>) if it holds at least a quarter of it,
        otherwise everything but the boilerplate, otherwise everything (a page made only of menus)."""
        everything = self.text(lambda boiler, in_main: True)
        main_text = self.text(lambda boiler, in_main: in_main and not boiler)
        if main_text and len(main_text) * 4 >= len(everything):
            return main_text
        return self.text(lambda boiler, in_main: not boiler) or everything


JS_REDIRECTION = re.compile(
    r"""(?:window\.|document\.|top\.|self\.)?location(?:\.href)?\s*(?:=|\.replace\(|\.assign\()\s*["']([^"']+)["']""")


def parse_refresh(content):
    """« 0; url=https://… » → (delay, address); (None, "") if it is not one."""
    m = re.match(r"\s*(\d+)(?:\.\d*)?\s*(?:[;,]\s*(?:url\s*=\s*)?[\"']?([^\"'\s]+)[\"']?)?", content or "", re.I)
    if not m or not m.group(2):
        return None, ""
    return int(m.group(1)), m.group(2)


# --- The tool ---------------------------------------------------------------------------


def site_domain(host):
    return host[4:] if host.startswith("www.") else host


def status_label(code):
    return f"{code} ({STATUS_TEXT[code]})" if code in STATUS_TEXT else str(code)


def size_label(n):
    return f"{n} octets" if n < 1024 else f"{n // 1024} Ko" if n < 1024 * 1024 else f"{n / 1048576:.1f} Mo"


def lire_page(url="", caracteres=DEFAULT_CHARS, debut=0):
    caracteres = max(500, min(int(caracteres or DEFAULT_CHARS), MAX_CHARS))
    debut = max(0, int(debut or 0))
    scheme, host, port, target, address = normalise(url)
    start_host = host
    hops = []          # (status or "meta refresh", from, to)
    seen = {address}
    deadline = time.monotonic() + TOTAL_TIMEOUT_S
    while True:
        if time.monotonic() > deadline:
            raise Refusal(f"Les redirections prennent plus de {TOTAL_TIMEOUT_S} secondes ; j'arrête à {address}.")
        try:
            status, headers, body, truncated = fetch_once(scheme, host, port, target)
        except Refusal as e:
            if not hops:
                raise
            raise Refusal(f"{e} (C'est là que mène la redirection depuis {hops[0][1]}.)")
        next_url, comment = None, None
        if status in (301, 302, 303, 307, 308) and headers.get("Location"):
            next_url, comment = urllib.parse.urljoin(address, headers["Location"].strip()), status
        page = None
        content_type = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if next_url is None and content_type in ("text/html", "application/xhtml+xml") or (
                next_url is None and not content_type and body.lstrip()[:1] == b"<"):
            body = decompress_body(body, headers.get("Content-Encoding"))
            page = PageReader()
            page.feed(body.decode(charset_of(headers, body), "replace"))
            page.close()
            delay, dst = parse_refresh(page.refresh)
            if dst and delay <= REFRESH_MAX_S:
                next_url, comment = urllib.parse.urljoin(address, dst), "meta refresh"
        if next_url is None:
            break
        if len(hops) >= MAX_HOPS:
            raise Refusal(f"Plus de {MAX_HOPS} redirections à partir de {hops[0][1]} ; j'arrête là. "
                          f"La dernière menait à {next_url}.")
        try:
            next_hop = normalise(next_url)
        except Refusal as e:
            raise Refusal(f"{address} redirige vers {next_url}, que je ne lis pas : {e}")
        hops.append((comment, address, next_hop[4]))
        if next_hop[4] in seen:
            raise Refusal("Les redirections tournent en rond : " + " → ".join([hops[0][1]] + [s[2] for s in hops]) + ".")
        seen.add(next_hop[4])
        scheme, host, port, target, address = next_hop

    lines = []
    if hops:
        if site_domain(host) != site_domain(start_host):
            lines.append(f"Attention : {start_host} redirige vers un AUTRE site, {host}. "
                         f"La page lue est celle de {host}.")
        else:
            lines.append(f"L'adresse redirige, sans changer de site ({host}).")
        lines.append(f"Adresse demandée : {hops[0][1]}")
        lines.append(f"Redirections ({len(hops)}) :")
        for i, (comment, src, dst) in enumerate(hops, 1):
            what = status_label(comment) if isinstance(comment, int) else "balise meta refresh dans la page"
            lines.append(f"  {i}. {what} : {src} → {dst}")
        lines.append(f"Adresse finale : {address}")
    else:
        lines.append(f"Adresse : {address} (aucune redirection).")
    ctype = headers.get("Content-Type") or "type inconnu"
    lines.append(f"Réponse : {status_label(status)}, {ctype.split(';')[0]}, {size_label(len(body))}"
                 + (" (coupé : page trop lourde)" if truncated else "") + ".")
    if status >= 400:
        lines.append("La page répond par une erreur : ce qui suit est la page d'erreur du site, pas le contenu voulu.")

    if page is None:
        content_type = ctype.split(";")[0].strip().lower()
        if content_type.startswith("text/") or content_type.endswith(("json", "xml")):
            body = decompress_body(body, headers.get("Content-Encoding"))
            text = body.decode(charset_of(headers, body), "replace").strip()
        else:
            lines.append(f"Ce n'est pas une page de texte ({content_type or 'type inconnu'}) : je n'en extrais rien.")
            return "\n".join(lines)
    else:
        title = re.sub(r"\s+", " ", page.title).strip()
        if title:
            lines.append(f"Titre : {title}")
        if page.lang:
            lines.append(f"Langue : {page.lang}")
        if page.canonical:
            canon = urllib.parse.urljoin(address, page.canonical)
            canon_host = urllib.parse.urlsplit(canon).hostname or ""
            if site_domain(canon_host) != site_domain(host):
                lines.append(f"Adresse canonique sur un autre site : {canon}")
        delay, dst = parse_refresh(page.refresh)
        if dst and delay > REFRESH_MAX_S:
            lines.append(f"La page renvoie vers {urllib.parse.urljoin(address, dst)} après {delay} s (non suivi).")
        text = page.readable()
        # A nearly empty page that assigns window.location is a redirect;
        # in a real page, the same line is a button or a menu.
        js = len(text) < 300 and JS_REDIRECTION.search(body.decode("utf-8", "replace"))
        if js and urllib.parse.urljoin(address, js.group(1)) != address:
            lines.append(f"La page semble rediriger en JavaScript vers {urllib.parse.urljoin(address, js.group(1))} "
                         "(non suivi : je n'exécute pas le JavaScript).")

    if not body.strip():
        lines.append("La page est vide.")
        return "\n".join(lines)
    if not text:
        lines.append("La page ne contient aucun texte lisible (elle s'affiche peut-être entièrement en JavaScript).")
        return "\n".join(lines)
    chunk = text[debut:debut + caracteres]
    if debut >= len(text):
        lines.append(f"Le texte fait {len(text)} caractères ; rien après le caractère {debut}.")
        return "\n".join(lines)
    lines.append(f"Texte ({len(text)} caractères"
                 + (f", à partir du caractère {debut}" if debut else "") + ") :")
    lines.append("")
    lines.append(chunk)
    if debut + caracteres < len(text):
        lines.append("")
        lines.append(f"[…] Suite coupée : rappeler avec debut={debut + caracteres} pour lire la suite.")
    return "\n".join(lines)


TOOLS = {
    "lire_page": (lire_page, {
        "description": "Va chercher une page web EN DIRECT et rend son texte lisible, sans menus ni scripts. "
                       "Suit les redirections et les dit EN PREMIER : chaque saut, l'adresse finale, et un "
                       "avertissement quand on aboutit sur un autre site. À utiliser pour vérifier ce qu'une "
                       "page dit vraiment aujourd'hui, ou où mène une adresse, plutôt que de se fier à un résultat "
                       "de recherche (un index peut garder une vieille copie). Pages publiques seulement.",
        "inputSchema": {"type": "object", "properties": {
            "url": {"type": "string",
                    "description": "L'adresse à lire, avec ou sans https:// (« exemple.com », "
                                   "« https://exemple.com/page »)."},
            "caracteres": {"type": "integer", "minimum": 500, "maximum": MAX_CHARS, "default": DEFAULT_CHARS,
                           "description": "Combien de caractères de texte rendre au plus."},
            "debut": {"type": "integer", "minimum": 0, "default": 0,
                      "description": "Où commencer dans le texte, pour lire la suite d'une longue page."},
        }, "required": ["url"]},
    }),
}
for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": True}

INSTRUCTIONS = ("Lit une page web en direct : son texte, et surtout où elle mène (redirections, adresse finale, "
                "changement de site). Pour vérifier une page plutôt que de se fier à un index de recherche.")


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
            "serverInfo": {"name": "web", "title": "Lecture de pages web", "version": "1.0.0"},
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
        except Refusal as e:
            text, is_error = str(e), True
        except ssl.SSLCertVerificationError as e:
            text, is_error = (f"Le certificat HTTPS du site n'est pas valide ({e.verify_message}) : "
                              "je ne lis pas une page dont je ne peux pas vérifier l'origine."), True
        except ConnectionRefusedError:
            text, is_error = "Le site refuse la connexion.", True
        except (TimeoutError, socket.timeout):
            text, is_error = f"Le site n'a pas répondu en {TIMEOUT_S} secondes.", True
        except (OSError, HTTPException, ValueError, zlib.error, urllib.error.URLError) as e:
            print(f"web: {params.get('name')} failed: {e!r}", file=sys.stderr, flush=True)
            reason = getattr(e, "reason", None) or getattr(e, "strerror", None) or type(e).__name__
            text, is_error = f"Je n'arrive pas à lire cette page : {reason}.", True
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return err(-32601, f"Méthode inconnue : {method}")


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
    server_version = "web-mcp/1.0"

    def _send(self, code, body=None, ctype="application/json"):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode())
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if code == 405:
            self.send_header("Allow", "POST")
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
            return self._send(200, b"ok\n", "text/plain")
        # No server-side SSE stream: the specification asks for 405 in that case.
        self._send(405 if self.path.startswith("/mcp") else 404)

    def do_DELETE(self):
        self._send(405 if self.path.startswith("/mcp") else 404)

    def do_POST(self):
        if self.path.split("?")[0] != "/mcp":
            return self._send(404)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(413)
        body = self.rfile.read(length)
        self.notes = who_is_calling("/mcp", "", self.headers, body)
        _call.notes = self.notes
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
        # One line per request, without the client's address or the requested page.
        notes = " ".join(f"{k}={v}" for k, v in getattr(self, "notes", {}).items())
        print(f"web: {self.command} {self.path.split("?")[0]} {args[1] if len(args) > 1 else ''} {notes}".rstrip(),
              file=sys.stderr, flush=True)


if __name__ == "__main__":
    print(f"web: listening on {HOST or '*'}:{PORT}", file=sys.stderr, flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
