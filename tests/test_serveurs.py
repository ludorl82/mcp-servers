"""Offline tests of the servers: the MCP protocol and the configuration.

No network call: every case stops before the API (unknown tool, unknown
team, missing place), or only touches the local HTTP server. For `web`, a
fake site on 127.0.0.1 plays the redirects; only this test lifts the refusal
of local addresses.

    python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVERS = {"hockey": "match_lnh", "meteo": "meteo", "articles": "chercher_articles", "web": "lire_page"}
ENV_VARS = ("HOCKEY_EQUIPE", "METEO_LIEU", "METEO_NOM", "HOST", "PORT")


def load_server(name, **env):
    """Load <name>/server.py as a fresh module, with these environment variables."""
    for k in ENV_VARS:
        os.environ.pop(k, None)
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(f"serveur_{name}", ROOT / name / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(m, method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return m.handle(msg)


class Protocol(unittest.TestCase):
    def test_every_server(self):
        for name, tool in SERVERS.items():
            with self.subTest(server=name):
                m = load_server(name)
                init = call(m, "initialize", {"protocolVersion": "2025-06-18"})["result"]
                self.assertEqual(init["protocolVersion"], "2025-06-18")
                self.assertEqual(init["serverInfo"]["name"], name)
                self.assertTrue(init["instructions"])
                # An unknown version gets the most recent one the server speaks.
                other = call(m, "initialize", {"protocolVersion": "1999-01-01"})["result"]
                self.assertEqual(other["protocolVersion"], m.PROTOCOLS[0])
                tools = call(m, "tools/list")["result"]["tools"]
                self.assertIn(tool, [o["name"] for o in tools])
                for o in tools:
                    self.assertTrue(o["description"])
                    self.assertEqual(o["inputSchema"]["type"], "object")
                    self.assertTrue(o["annotations"]["readOnlyHint"])
                self.assertEqual(call(m, "ping")["result"], {})
                self.assertIsNone(m.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
                self.assertEqual(call(m, "n/importe")["error"]["code"], -32601)
                self.assertEqual(m.handle({"id": 3, "method": "ping"})["error"]["code"], -32600)
                self.assertEqual(call(m, "tools/call", {"name": "absent"})["error"]["code"], -32602)
                bad = call(m, "tools/call", {"name": tool, "arguments": [1]})
                self.assertEqual(bad["error"]["code"], -32602)


class Hockey(unittest.TestCase):
    def test_default_team(self):
        self.assertEqual(load_server("hockey").DEFAULT, "MTL")
        m = load_server("hockey", HOCKEY_EQUIPE="Oilers")
        self.assertEqual(m.DEFAULT, "EDM")
        self.assertIn("les Oilers d'Edmonton", m.TEAM_PARAM["description"])
        self.assertIn("Les Oilers d'Edmonton par défaut", m.INSTRUCTIONS)

    def test_unknown_team_at_startup(self):
        with self.assertRaises(SystemExit):
            load_server("hockey", HOCKEY_EQUIPE="Bruins")

    def test_unknown_team_at_call(self):
        m = load_server("hockey")
        r = call(m, "tools/call", {"name": "match_lnh", "arguments": {"equipe": "Bruins"}})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("n'est pas une équipe canadienne", r["content"][0]["text"])


class Meteo(unittest.TestCase):
    def test_no_default_place(self):
        m = load_server("meteo")
        self.assertIn("Obligatoire", m.PLACE_PARAM["description"])
        self.assertNotIn("maison", m.INSTRUCTIONS)
        r = call(m, "tools/call", {"name": "meteo", "arguments": {}})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("aucun lieu par défaut", r["content"][0]["text"])

    def test_place_never_leaks(self):
        m = load_server("meteo", METEO_LIEU="Sherbrooke", METEO_NOM="le chalet")
        texts = m.INSTRUCTIONS + json.dumps(call(m, "tools/list")["result"], ensure_ascii=False)
        self.assertNotIn("Sherbrooke", texts)
        self.assertIn("le chalet", texts)


class FakeSite(BaseHTTPRequestHandler):
    """Two "sites" on the same port, told apart by the Host header."""
    PAGES = {
        "/": (200, "<html lang='fr'><head><title>Accueil</title></head><body>"
                   "<nav>Menu Accueil Contact</nav><main><h1>Bonjour</h1><p>Le <b>vrai</b> texte.</p>"
                   "<svg><title>icône</title></svg></main><footer>Pied</footer></body></html>"),
        "/vieux": (301, "/neuf"),
        "/neuf": (302, "http://ailleurs.test:{port}/profil"),
        "/profil": (200, "<title>Profil</title><p>Ailleurs, maintenant.</p>"),
        "/meta": (200, "<meta http-equiv='refresh' content='0; url=/'><p>On vous redirige…</p>"),
        "/boucle": (302, "/boucle2"),
        "/boucle2": (302, "/boucle"),
        "/fuite": (302, "http://10.0.0.1:{port}/"),
        "/texte": (200, "simple texte"),
        "/image": (200, "PNG"),
    }

    def do_GET(self):
        code, content = self.PAGES.get(self.path, (404, "<p>Introuvable</p>"))
        self.send_response(code)
        if 300 <= code < 400:
            self.send_header("Location", content.format(port=self.server.server_address[1]))
            content = ""
        ctype = {"/texte": "text/plain", "/image": "image/png"}.get(self.path, "text/html; charset=utf-8")
        body = content.encode()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Web(unittest.TestCase):
    def setUp(self):
        self.m = load_server("web")
        site = ThreadingHTTPServer(("127.0.0.1", 0), FakeSite)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        self.addCleanup(site.shutdown)
        self.port = site.server_address[1]
        # The fake site is on 127.0.0.1: lift the refusal for its names only,
        # and accept its port (the server only reads 80 and 443).
        real_check = self.m.check_host
        self.m.check_host = lambda host, port: "127.0.0.1" if host.endswith(".test") else real_check(host, port)
        self.m.PORTS = {"http": self.port, "https": 443}

    def read_page(self, path, host="site.test", **args):
        r = call(self.m, "tools/call", {"name": "lire_page",
                                        "arguments": {"url": f"http://{host}:{self.port}{path}", **args}})
        return r["result"]["content"][0]["text"], r["result"]["isError"]

    def test_text_without_boilerplate(self):
        text, is_error = self.read_page("/")
        self.assertFalse(is_error)
        self.assertIn("aucune redirection", text)
        self.assertIn("Titre : Accueil", text)
        self.assertIn("Langue : fr", text)
        self.assertIn("Bonjour\nLe vrai texte.", text)
        for absent in ("Menu", "Pied", "icône"):
            self.assertNotIn(absent, text)

    def test_redirects_to_another_site(self):
        text, is_error = self.read_page("/vieux")
        self.assertFalse(is_error)
        self.assertTrue(text.startswith("Attention : site.test redirige vers un AUTRE site, ailleurs.test."), text)
        self.assertIn("Redirections (2)", text)
        # The fake site's port passes for the default port: the addresses are given without it.
        self.assertIn("1. 301 (déplacée pour de bon) : http://site.test/vieux → http://site.test/neuf", text)
        self.assertIn("2. 302 (déplacée pour l'instant) : http://site.test/neuf → http://ailleurs.test/profil", text)
        self.assertIn("Adresse finale : http://ailleurs.test/profil", text)
        self.assertIn("Ailleurs, maintenant.", text)

    def test_meta_refresh(self):
        text, _ = self.read_page("/meta")
        self.assertIn("balise meta refresh", text)
        self.assertIn("sans changer de site", text)
        self.assertIn("Le vrai texte.", text)

    def test_redirect_to_private_address(self):
        text, is_error = self.read_page("/fuite")
        self.assertTrue(is_error)
        self.assertIn("pas sur Internet (10.0.0.1)", text)
        self.assertIn("redirection depuis http://site.test/fuite", text)

    def test_loop(self):
        text, is_error = self.read_page("/boucle")
        self.assertTrue(is_error)
        self.assertIn("tournent en rond", text)

    def test_errors_and_types(self):
        text, is_error = self.read_page("/absente")
        self.assertFalse(is_error)
        self.assertIn("404 (introuvable)", text)
        self.assertIn("page d'erreur du site", text)
        self.assertIn("simple texte", self.read_page("/texte")[0])
        self.assertIn("pas une page de texte (image/png)", self.read_page("/image")[0])

    def test_continuation(self):
        text, _ = self.read_page("/", caracteres=500, debut=10)
        self.assertIn("à partir du caractère 10", text)

    def test_refusals(self):
        m = load_server("web")
        for url, reason in (("http://127.0.0.1/", "pas sur Internet"), ("http://10.1.2.3/", "pas sur Internet"),
                            ("http://169.254.169.254/latest/", "pas sur Internet"), ("http://[::1]/", "pas sur Internet"),
                            ("http://[::ffff:192.168.0.1]/", "pas sur Internet"), ("http://100.64.0.1/", "pas sur Internet"),
                            ("ftp://exemple.com/", "http ou https"), ("exemple.com:22", "port 22"),
                            ("https://moi:secret@exemple.com/", "mot de passe"), ("", "Il faut une adresse")):
            with self.subTest(url=url):
                r = call(m, "tools/call", {"name": "lire_page", "arguments": {"url": url}})["result"]
                self.assertTrue(r["isError"])
                self.assertIn(reason, r["content"][0]["text"])


class Http(unittest.TestCase):
    def test_transport(self):
        m = load_server("hockey", HOST="127.0.0.1")
        server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/healthz") as r:
            self.assertEqual(r.read(), b"ok\n")
        body = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                           {"jsonrpc": "2.0", "method": "notifications/initialized"}]).encode()
        req = urllib.request.Request(base + "/mcp", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.load(r), [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        for path, code in (("/mcp", 405), ("/ailleurs", 404)):
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + path)
            self.assertEqual(e.exception.code, code)
        with urllib.request.urlopen(urllib.request.Request(base + "/mcp", method="HEAD")) as r:
            self.assertEqual((r.status, r.read()), (200, b""))


PUBLIC_SERVERS = ("hockey", "meteo", "articles")


class OpenOAuth(unittest.TestCase):
    def setUp(self):
        m = load_server("meteo", HOST="127.0.0.1")
        server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def fetch(self, path, body=None, ctype="application/json"):
        req = urllib.request.Request(self.base + path, body, {"Content-Type": ctype} if body else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, json.loads(e.read() or b"null")

    def test_same_block_everywhere(self):
        def block(name):
            t = (ROOT / name / "server.py").read_text()
            return t[t.index("# --- Open OAuth"):t.index("# --- end of open OAuth ---")]
        for name in PUBLIC_SERVERS[1:]:
            with self.subTest(server=name):
                self.assertEqual(block(name), block(PUBLIC_SERVERS[0]))

    def test_metadata(self):
        code, _, resource = self.fetch("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(code, 200)
        self.assertEqual(resource["resource"], self.base + "/mcp")
        code, _, server = self.fetch("/.well-known/oauth-authorization-server")
        self.assertEqual(server["issuer"], resource["authorization_servers"][0])
        self.assertEqual(server["registration_endpoint"], self.base + "/register")
        self.assertIn("S256", server["code_challenge_methods_supported"])

    def test_full_flow(self):
        redirect = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1-meteo_tptpt_net"
        code, _, client = self.fetch("/register", json.dumps(
            {"client_name": "Google", "redirect_uris": [redirect], "token_endpoint_auth_method": "client_secret_post"}).encode())
        self.assertEqual(code, 201)
        self.assertTrue(client["client_id"] and client["client_secret"])
        q = urllib.parse.urlencode({"client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
                                    "state": "abc", "code_challenge": "x", "code_challenge_method": "S256"})
        opener = urllib.request.build_opener(type("SansSuivre", (urllib.request.HTTPRedirectHandler,),
                                                  {"redirect_request": lambda *a: None}))
        with self.assertRaises(urllib.error.HTTPError) as e:
            opener.open(self.base + "/authorize?" + q)
        self.assertEqual(e.exception.code, 302)
        location = urllib.parse.urlparse(e.exception.headers["Location"])
        self.assertEqual(location._replace(query="").geturl(), redirect)
        p = dict(urllib.parse.parse_qsl(location.query))
        self.assertEqual(p["state"], "abc")
        code, headers, token = self.fetch("/token", urllib.parse.urlencode(
            {"grant_type": "authorization_code", "code": p["code"], "code_verifier": "y"}).encode(),
            "application/x-www-form-urlencoded")
        self.assertEqual((code, token["token_type"]), (200, "Bearer"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        code, _, _ = self.fetch("/token", b"grant_type=password", "application/x-www-form-urlencoded")
        self.assertEqual(code, 400)

    def test_no_open_redirect(self):
        for redirect in ("https://ailleurs.example/cb", "https://claude.ai/api/mcp/auth_callback/x",
                         "https://oauth-redirect.googleusercontent.com.ailleurs.example/r/x"):
            with self.subTest(redirect=redirect):
                q = urllib.parse.urlencode({"redirect_uri": redirect, "response_type": "code"})
                code, headers, _ = self.fetch("/authorize?" + q)
                self.assertEqual(code, 400)
                self.assertIsNone(headers["Location"])

    def test_mcp_without_token(self):
        code, _, r = self.fetch("/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode())
        self.assertEqual((code, r["result"]), (200, {}))
        code, _, _ = self.fetch("/register", b"{}")
        self.assertEqual(code, 400)


class WhoIsCalling(unittest.TestCase):
    def test_same_block_everywhere(self):
        def block(name):
            t = (ROOT / name / "server.py").read_text()
            return t[t.index("# --- Who is calling"):t.index("# --- end of who is calling ---")]
        for name in list(SERVERS)[1:]:
            with self.subTest(server=name):
                self.assertEqual(block(name), block("hockey"))

    def test_log_line_says_who_without_secrets(self):
        m = load_server("meteo", HOST="127.0.0.1")
        server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        redirect = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1-meteo_tptpt_net"
        opener = urllib.request.build_opener(type("SansSuivre", (urllib.request.HTTPRedirectHandler,),
                                                  {"redirect_request": lambda *a: None}))

        def fetch(path, body=None, ctype="application/json"):
            req = urllib.request.Request(base + path, body, {"User-Agent": "Google-Gemini/2.0 (x; y)",
                                                             "Content-Type": ctype})
            try:
                with opener.open(req) as r:
                    return json.loads(r.read() or b"null")
            except urllib.error.HTTPError as e:
                return e

        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            client = fetch("/register", json.dumps({"client_name": "Gemini Connecteur", "redirect_uris": [redirect],
                                                    "token_endpoint_auth_method": "client_secret_post"}).encode())
            e = fetch("/authorize?" + urllib.parse.urlencode({"client_id": client["client_id"], "redirect_uri": redirect,
                                                                 "response_type": "code"}))
            code = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(e.headers["Location"]).query))["code"]
            token = fetch("/token", urllib.parse.urlencode({"grant_type": "authorization_code", "code": code}).encode(),
                          "application/x-www-form-urlencoded")
            fetch("/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "inconnu", "arguments": {}}}).encode())
            server.shutdown()
        lines = log.getvalue().splitlines()
        self.assertIn("meteo: POST /register 201 ua=Google-Gemini/2.0 client=Gemini_Connecteur", lines)
        self.assertIn("meteo: GET /authorize 302 ua=Google-Gemini/2.0 retour=oauth-redirect.googleusercontent.com", lines)
        self.assertIn("meteo: POST /token 200 ua=Google-Gemini/2.0 grant=authorization_code", lines)
        self.assertIn("meteo: POST /mcp 200 ua=Google-Gemini/2.0 rpc=tools/call:inconnu erreur=-32602", lines)
        for secret in (client["client_id"], client["client_secret"], code, token["access_token"], token["refresh_token"]):
            self.assertNotIn(secret, log.getvalue())


class AcceptedArguments(unittest.TestCase):
    """What Gemini sends (2026-10-30): extra arguments, nulls, JSON text."""

    def test_same_block_everywhere(self):
        def block(name):
            t = (ROOT / name / "server.py").read_text()
            return t[t.index("# --- Accepted arguments"):t.index("# --- end of accepted arguments ---")]
        for name in list(SERVERS)[1:]:
            with self.subTest(server=name):
                self.assertEqual(block(name), block("hockey"))

    def test_like_gemini(self):
        for name in SERVERS:
            with self.subTest(server=name):
                m = load_server(name)
                m.TOOLS["sans_parametre"] = (lambda: "rien", {})
                m.TOOLS["optionnel"] = (lambda a=1: f"a={a}", {})
                m.TOOLS["requis"] = (lambda a: f"a={a}", {})

                def text(tool, args, absent=False):
                    p = {"name": tool} if absent else {"name": tool, "arguments": args}
                    r = call(m, "tools/call", p)
                    self.assertNotIn("error", r, r)
                    return r["result"]["content"][0]["text"]

                m._call.notes = notes = {}
                self.assertEqual(text("sans_parametre", None, absent=True), "rien")
                for args in (None, {}, "", "{}"):
                    self.assertEqual(text("sans_parametre", args), "rien")
                self.assertEqual(notes, {})
                self.assertEqual(text("sans_parametre", {"query": "état", "zz": 2}), "rien")
                self.assertEqual(notes, {"ignores": "query+zz"})
                self.assertEqual(text("optionnel", {"a": None}), "a=1")
                self.assertEqual(text("optionnel", '{"a": 5, "b": 0}'), "a=5")
                self.assertEqual(text("requis", {"a": 3, "en_trop": True}), "a=3")
                for args, note in (([1], "list"), ("pas du json", "texte"), (7, "int")):
                    r = call(m, "tools/call", {"name": "sans_parametre", "arguments": args})
                    self.assertEqual(r["error"]["code"], -32602)
                    self.assertEqual(notes["args"], note)
                # A missing required argument is still a real error.
                self.assertEqual(call(m, "tools/call", {"name": "requis", "arguments": {"a": None}})["error"]["code"], -32602)
                del m._call.notes

    def test_hockey_renames(self):
        m = load_server("hockey")
        self.assertEqual(m.accepted_arguments(lambda equipe_=None, jour_=None: None,
                                              {"equipe": "Oilers", "jour": None, "x": 1}, m.RENAMES),
                         {"equipe_": "Oilers"})

    def test_log_keeps_names(self):
        m = load_server("meteo")
        m._call.notes = notes = {}
        m.accepted_arguments(lambda: None, {"secret valeur\n": "ne sort pas"})
        self.assertEqual(notes, {"ignores": "secret?valeur?"})
        del m._call.notes


if __name__ == "__main__":
    unittest.main()
