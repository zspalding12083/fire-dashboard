"""Small web server: the page, its JSON, a health check, and loading a state when someone picks one."""
import gzip
import hmac
import json
import os
import re
import sqlite3
import ssl
import sys
import threading
import traceback
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, unquote

from . import build, nfirs, store


class App:
    def __init__(self, db_path, title, nfirs_dir=None):
        self.db_path, self.title, self.nfirs_dir = db_path, title, nfirs_dir
        self._lock = threading.Lock()
        self._cache = OrderedDict()   # (refresh id, view key) -> json bytes; a refresh changes the id
        self._wake = threading.Event()
        store.connect(db_path).close()   # create or migrate the schema once, before serving
        threading.Thread(target=self._loader, name="state-loader", daemon=True).start()
        self._wake.set()                 # pick up anything queued before a restart

    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=60)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _files(db):
        """When the FCC license file and the 911 registry were last read."""
        try:
            return db.execute("SELECT group_concat(key || '=' || value) FROM fcc_meta").fetchone()[0]
        except sqlite3.OperationalError:
            return None

    def data(self, view, *args):
        """JSON bytes for a view, or None if it doesn't exist."""
        db = self._db()
        try:
            # a refresh changes the id; the FCC and 911 registry files are read after it, so they count too
            key = (db.execute("SELECT max(id) FROM refresh_log").fetchone()[0], self._files(db), view, args)
            with self._lock:
                if key in self._cache:
                    self._cache.move_to_end(key)
                    return self._cache[key]
            fn = {"state": build.state, "county": build.county, "dept": build.department,
                  "town": build.town, "muni": build.muni, "search": build.search,
                  "hist": build.history_year, "roads": build.roads}[view]
            result = fn(db, *args)
            body = None if result is None else json.dumps(result, separators=(",", ":")).encode()
            if view == "roads" and result and result.get("missing"):
                return body   # some roads couldn't be fetched: try again next time
            with self._lock:
                self._cache[key] = body
                while len(self._cache) > 300:
                    self._cache.popitem(last=False)
            return body
        finally:
            db.close()

    def states(self):
        db = self._db()
        try:
            files = [os.path.basename(p) for p in nfirs.zips(self.nfirs_dir)]
            return json.dumps(build.states_list(db, files), separators=(",", ":")).encode()
        finally:
            db.close()

    def request_load(self, state):
        db = self._db()
        try:
            store.request_state(db, state)
        finally:
            db.close()
        self._wake.set()

    def _loader(self):
        """Background worker: loads queued states one at a time (waits for the nightly refresh if it runs)."""
        while True:
            self._wake.wait()
            self._wake.clear()
            try:
                with store.write_lock(self.db_path):
                    db = store.connect(self.db_path)
                    try:
                        store.load_queued(db, self.nfirs_dir, log=lambda m: print(m, flush=True))
                    finally:
                        db.close()
            except Exception:
                traceback.print_exc()

    def page(self):
        html = resources.files("firedash").joinpath("static/index.html").read_text()
        return html.replace("{{TITLE}}", self.title).encode()


def make_handler(app, key=None):
    """key: for the HTTPS port the WordPress plugin uses. Every request there must carry it in
    X-Firedash-Key, and that port is read-only (no loading states)."""
    class H(BaseHTTPRequestHandler):
        server_version = "firedash"
        timeout = 30 if key else None   # a client that stalls gives up its thread

        def _keyed(self):
            if key is None:
                return True
            if hmac.compare_digest((self.headers.get("X-Firedash-Key") or "").encode(), key.encode()):
                return True
            self.log_error("refused %s %s from %s: wrong or missing key", self.command, self.path[:80], self.client_address[0])
            self._send(401, b'{"error":"key required"}', "application/json")
            return False

        def _send(self, code, body, ctype):
            self.send_response(code)
            if len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, 5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            if not self._keyed():
                return
            path, _, query = self.path.partition("?")
            qs = parse_qs(query)
            try:
                body = None
                if key and path == "/healthz":   # for the plugin's connection test: says who called
                    self._send(200, json.dumps({"ok": True, "from": self.client_address[0]}).encode(), "application/json")
                    return
                if path in ("/", "/index.html"):
                    self._send(200, app.page(), "text/html; charset=utf-8")
                    return
                if path == "/api/states.json":
                    body = app.states()
                elif path == "/api/state.json":                      # old link: New York
                    body = app.data("state", "NY")
                elif m := re.fullmatch(r"/api/state/([A-Z]{2})\.json", path):
                    body = app.data("state", m.group(1))
                elif m := re.fullmatch(r"/api/search/([A-Z]{2})\.json", path):
                    body = app.data("search", m.group(1))
                elif m := re.fullmatch(r"/api/history/(state|county|muni|town|dept)/([A-Z]{2}|\d{5}|\d{10}|FD\d{8})\.json", path):
                    y = (qs.get("year") or [""])[0]
                    name = (qs.get("name") or [""])[0].strip()[:80] or None
                    body = app.data("hist", m.group(1), m.group(2), int(y), name) if re.fullmatch(r"(19|20)\d\d", y) else None
                elif m := re.fullmatch(r"/api/muni/(\d{10})\.json", path):
                    body = app.data("muni", m.group(1))
                elif m := re.fullmatch(r"/api/town/([A-Z]{2})\.json", path):
                    name = (qs.get("name") or [""])[0].strip()[:80]
                    body = app.data("town", m.group(1), name) if name else None
                elif m := re.fullmatch(r"/api/county/(\d{5})\.json", path):
                    body = app.data("county", m.group(1))
                elif m := re.fullmatch(r"/api/roads/(FD\d{8})\.json", path):
                    body = app.data("roads", m.group(1))
                elif m := re.fullmatch(r"/api/dept/(FD\d{8})\.json", path):
                    month = (qs.get("month") or [None])[0]
                    body = app.data("dept", m.group(1), month if month and re.fullmatch(r"\d{4}-\d{2}", month) else None)
                if body is not None:
                    self._send(200, body, "application/json")
                elif path.startswith("/api/"):
                    self._send(404, b'{"error":"not found"}', "application/json")
                elif path == "/healthz":
                    self._send(200, b"ok\n", "text/plain")
                else:
                    self._send(404, b"not found\n", "text/plain")
            except Exception as e:
                self.log_error("error serving %s: %r", path, e)
                self._send(500, b"server error\n", "text/plain")

        do_HEAD = do_GET

        def do_POST(self):
            if not self._keyed():
                return
            if key is not None:
                self._send(403, b'{"error":"read-only"}', "application/json")
                return
            path = self.path.partition("?")[0]
            # only from this page: a cross-site form post can't set this header without a preflight
            if self.headers.get("X-Firedash") != "1":
                self._send(403, b'{"error":"forbidden"}', "application/json")
                return
            m = re.fullmatch(r"/api/states/([A-Z]{2})/load", path)
            if not m or m.group(1) not in store.STATES:
                self._send(404, b'{"error":"not found"}', "application/json")
                return
            try:
                app.request_load(m.group(1))
                self._send(202, app.states(), "application/json")
            except Exception as e:
                self.log_error("error queueing %s: %r", path, e)
                self._send(500, b'{"error":"server error"}', "application/json")

        def log_message(self, fmt, *args):
            pass   # quiet; errors still go through log_error

        def log_error(self, fmt, *args):
            super().log_message(fmt, *args)

    return H


class QuietTLSServer(ThreadingHTTPServer):
    """Internet scanners and dropped connections fail the TLS handshake all day; one line, no traceback."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (ssl.SSLError, ConnectionError, TimeoutError, OSError)):
            print(f"https: {client_address[0]}: {type(e).__name__}", flush=True)
        else:
            super().handle_error(request, client_address)


def serve(db_path, host, port, title, nfirs_dir=None, tls_port=None, tls_dir=None, key_file=None):
    app = App(db_path, title, nfirs_dir)
    if tls_port:
        key = open(key_file).read().strip()
        if len(key) < 24:
            raise SystemExit(f"{key_file}: the key is too short")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(os.path.join(tls_dir, "cert.pem"), os.path.join(tls_dir, "key.pem"))
        tls = QuietTLSServer(("0.0.0.0", tls_port), make_handler(app, key))
        # the handshake happens in the request's own thread, so a slow client can't hold up the others
        tls.socket = ctx.wrap_socket(tls.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=tls.serve_forever, name="https", daemon=True).start()
        print(f"firedash serving HTTPS for the WordPress plugin on port {tls_port} (key required)", flush=True)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"firedash serving on http://{host}:{port}/", flush=True)
    httpd.serve_forever()
