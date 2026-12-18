"""Actual TLS Nginx auth_request + private Waitress + managed broker.

The platform session checker is a controlled fixture, not PAM/device acceptance.
Set UTILIZATION_TEST_NGINX to a binary built with SSL and auth_request.
"""
import ast
from http.cookies import SimpleCookie
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
from urllib.parse import urlencode

import pytest

pytest.importorskip("flask")
pytest.importorskip("waitress")

from flask import Blueprint, Flask, render_template, request
from waitress import create_server
from beacon_live.runtime import SessionPhase
from beacon_live.web import create_app
from scripts import install_web_integration as install
from scripts.install_web_integration import proxy_headers
from test_service import service, until
from test_web_install import copy_webui_fixture

NGINX = os.environ.get("UTILIZATION_TEST_NGINX") or shutil.which("nginx")
pytestmark = pytest.mark.skipif(not NGINX or not shutil.which("openssl"), reason="Optional real Nginx TLS/auth_request integration")
TOKEN = "a" * 64
ROOT = Path(__file__).resolve().parents[1]


def serve_unix(app, path):
    server = create_server(app, unix_socket=str(path), unix_socket_perms="600")
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, thread


def close_server(pair):
    server, thread = pair
    server.trigger.pull_trigger(server.close)
    thread.join(3)
    server.task_dispatcher.shutdown()
    assert not thread.is_alive()


def webui_signin_app(package, store, monkeypatch):
    """Load the reviewed auth module and request hooks with a fake Core boundary."""
    clock = [10]
    account = {"active": True, "password_fingerprint": "initial"}

    def core_request(method, url, *, json_body, **kwargs):
        assert method == "POST"
        if url.endswith("/account"):
            assert json_body == {"username": "fixture-admin"}
            return SimpleNamespace(json=lambda: dict(account))
        assert url.endswith("/auth/pam")
        assert json_body == {"username": "fixture-admin", "password": "fixture-password"}
        return SimpleNamespace(json=lambda: {"status": "success"})

    for name, values in (
        ("requests", dict(RequestException=OSError, HTTPError=OSError)),
        ("wlanpi_webui.auth", dict(bp=Blueprint("auth", __name__))),
        ("wlanpi_webui.config", dict(get_hostname=lambda: "WLAN Pi")),
        ("wlanpi_webui.utils", dict(boot_clock=lambda: clock[0], read_boot_id=lambda: "test-boot",
                                   make_api_request=core_request)),
        ("wlanpi_webui.cli.cli", dict(close_shell=lambda sid: None)),
    ):
        module = ModuleType(name)
        vars(module).update(values)
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("reviewed_webui_auth", package / "auth/auth.py")
    auth = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(auth)

    app = Flask("fixture_webui", template_folder=str(package / "templates"), static_folder="static")
    app.config.update(SECRET_KEY="fixture secret", SESSION_COOKIE_SECURE=True,
                      SESSION_STORE_PATH=store, MAX_SESSION_AGE=3600, IDLE_TIMEOUT=300)
    auth.init_auth(app)
    app.register_blueprint(auth.bp)
    app.context_processor(lambda: {"csrf_token": auth.get_csrf_token()})
    tree = ast.parse((package / "app.py").read_bytes())
    hooks = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
             and node.name in {"enforce_session_freshness", "require_login"}]
    settings = [node for node in tree.body if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id in {"POLL_HEADER", "BACKGROUND_ENDPOINTS", "STATIC_ENDPOINTS"}
        for target in node.targets)]
    exec(compile(ast.Module(body=[*settings, *hooks], type_ignores=[]), str(package / "app.py"), "exec"),
         vars(auth) | {"app": app, "is_htmx": lambda request: False, "reap_shell": lambda: None})

    @app.get("/apps")
    def apps():
        return render_template("partials/apps_cards.html")

    return app, clock, account


@pytest.mark.parametrize(("version", "preserve_route"), [("1.21.18", True), ("1.21.19", False)])
def test_webui_launcher_opens_utilization_with_platform_signin(tmp_path, monkeypatch, version, preserve_route):
    # Short socket paths work on both Linux and macOS.
    with tempfile.TemporaryDirectory(prefix="ut-up-", dir="/tmp") as folder:
        root = Path(folder)
        (root / "logs").mkdir()
        package = tmp_path / "wlanpi_webui"
        copy_webui_fixture(package, version)
        config_dir = root / "config"
        site = root / "webui.conf"
        shutil.copyfile(package / "wlanpi_webui.conf", site)
        unit = root / install.WEB_SERVICE
        plan = install.prepare(package, site, config_dir, unit)
        cards = package / "templates/partials/apps_cards.html"
        assert b'/utilization/' not in cards.read_bytes()
        # For an upgrade, Debian preserves the route but replaces the card template.
        for path, state in plan.files.items():
            if not preserve_route or path != cards:
                path.parent.mkdir(exist_ok=True)
                install._atomic_write(path, state)
        if preserve_route:
            repair = install.prepare(package, site, config_dir, unit)
            install._atomic_write(cards, repair.files[cards])

        front, backend, auth_socket = (root / name for name in ("front.sock", "backend.sock", "auth.sock"))
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        trust = ssl.create_default_context(cafile=str(cert))
        # Run the reviewed packaged site with temporary listeners, logs and TLS files.
        site_text = site.read_text()
        for port, listener in ((443, front), (80, root / "http.sock"), (8443, root / "speed.sock"),
                               (3443, root / "grafana.sock")):
            site_text = site_text.replace(f"listen {port}", f"listen unix:{listener}")
        for original, replacement in (
            ("/run/wlanpi_webui.sock", auth_socket), ("/run/wlanpi-utilization-web/web.sock", backend),
            ("/etc/nginx/ssl/self-signed-wlanpi.cert", cert), ("/etc/nginx/ssl/self-signed-wlanpi.key", key),
            ("/var/log/webui_access.log", root / "access.log"), ("/var/log/webui_error.log", root / "webui.log"),
        ):
            site_text = site_text.replace(original, str(replacement))
        site.write_text(site_text)
        conf = root / "nginx.conf"
        conf.write_text(f"""daemon off;
master_process off;
pid {root}/nginx.pid;
error_log {root}/nginx.log;
events {{}}
http {{
    root {root};
    client_body_temp_path {root}/client_body;
    proxy_temp_path {root}/proxy;
    include {site};
}}
""")
        args = [NGINX, "-p", folder, "-c", str(conf)]
        syntax = subprocess.run([*args, "-t"], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr
        auth, clock, account = webui_signin_app(package, root / "sessions.json", monkeypatch)
        auth_server = serve_unix(auth, auth_socket)
        app_server = serve_unix(create_app(proxy_token=plan.token, log_directory=tmp_path), backend)
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        class Connection(http.client.HTTPConnection):
            def connect(self):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(3)
                    sock.connect(str(front))
                    self.sock = trust.wrap_socket(sock, server_hostname="localhost")

        cookies = SimpleCookie()

        def exchange(path, *, form=None):
            headers = {"Cookie": "; ".join(f"{name}={cookie.coded_value}" for name, cookie in cookies.items())}
            if form is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            client = Connection("localhost", timeout=3)
            try:
                client.request("POST" if form is not None else "GET", path,
                               urlencode(form) if form is not None else None, headers)
                response = client.getresponse()
                for name, value in response.getheaders():
                    if name.lower() == "set-cookie":
                        cookies.load(value)
                return response.status, dict(response.getheaders()), response.read()
            finally:
                client.close()

        try:
            deadline = time.monotonic() + 5
            while not front.exists():
                assert process.poll() is None, process.communicate()[1].decode()
                assert time.monotonic() < deadline
                time.sleep(.02)
            assert exchange("/auth/check")[0] == 404
            for path in ("/apps", "/utilization/"):
                status, headers, _ = exchange(path)
                assert status == 302 and headers["Location"].endswith("/login")
            status, _, login = exchange("/login")
            assert status == 200
            csrf = re.search(rb'name="csrf_token" value="([^"]+)"', login)[1].decode()
            assert exchange("/login", form={"username": "fixture-admin", "password": "fixture-password",
                                             "csrf_token": csrf})[0] == 302
            status, _, apps = exchange("/apps")
            assert status == 200 and apps.count(b'href="/utilization/"') == 1
            assert b'<svg width="32" height="32" viewBox="0 0 20 20"' in apps
            href = re.search(rb'href="(/utilization/)" hx-boost="false"', apps)[1].decode()
            status, _, page = exchange(href)
            assert status == 200 and b"<title>Utilization</title>" in page
            assert exchange("/utilization/assets/utilization.js")[0] == 200
            account["password_fingerprint"] = "changed"
            clock[0] += 61
            assert exchange(href)[0] == 302
            assert exchange("/utilization/api/status")[0] == 401
        finally:
            process.terminate()
            process.communicate(timeout=5)
            close_server(app_server)
            close_server(auth_server)


def test_authenticated_tls_route_controls_downloads_expiry_logout_and_reconnect(service, tmp_path):
    owner, _ = service
    # Keep Unix paths short on macOS and Linux, independent of a long TMPDIR.
    with tempfile.TemporaryDirectory(prefix="ut-web-", dir="/tmp") as folder:
        root = Path(folder)
        front, backend, auth_socket = (root / name for name in ("front.sock", "backend.sock", "auth.sock"))
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=wlanpi-r5.local", "-addext", "subjectAltName=DNS:wlanpi-r5.local",
            "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        trust = ssl.create_default_context(cafile=str(cert))
        auth = Flask("fixture_auth")
        sessions = {"valid": 100}
        clock = [10]
        unavailable = [False]

        @auth.get("/auth/check")
        def check():
            if unavailable[0]:
                return "", 503
            return "", 200 if sessions.get(request.cookies.get("sid"), 0) > clock[0] else 401

        auth_server = serve_unix(auth, auth_socket)
        app_server = serve_unix(create_app(client=owner, log_directory=tmp_path, proxy_token=TOKEN), backend)
        headers_file = root / "headers.conf"
        headers_file.write_text(proxy_headers(TOKEN))
        headers_file.chmod(0o600)
        fragment = (ROOT / "integration/webui/utilization-nginx.conf").read_text().replace(
            "/etc/wlanpi-beacon-live/web-proxy.headers", str(headers_file)).replace(
            "/run/wlanpi-utilization-web/web.sock", str(backend))
        configuration = root / "nginx.conf"
        configuration.write_text(f'''daemon off;
master_process off;
pid {root}/nginx.pid;
error_log {root}/error.log info;
events {{ worker_connections 64; }}
http {{
    access_log off;
    client_body_temp_path {root}/client_body;
    proxy_temp_path {root}/proxy;
    server {{
        listen unix:{front} ssl;
        ssl_certificate {cert};
        ssl_certificate_key {key};
        error_page 401 = @login_redirect;
        location @login_redirect {{ return 302 /login; }}
        location = /login {{ return 200 "fixture sign-in"; }}
        location = /auth/check {{
            internal;
            proxy_pass http://unix:{auth_socket};
            proxy_pass_request_body off;
            proxy_set_header Content-Length "";
        }}
{fragment}
    }}
}}
''')
        subprocess.run([NGINX, "-t", "-p", folder, "-c", str(configuration)], check=True, capture_output=True)
        process = subprocess.Popen([NGINX, "-p", folder, "-c", str(configuration)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        class Connection(http.client.HTTPConnection):
            def connect(self):
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(3)
                sock.connect(str(front))
                self.sock = trust.wrap_socket(sock, server_hostname="wlanpi-r5.local")

        def get(path, *, cookie=None, method="GET", body=None, headers=None):
            client = Connection("wlanpi-r5.local", timeout=3)
            values = dict(headers or {})
            if cookie:
                values["Cookie"] = "sid=" + cookie
            if body is not None:
                values["Content-Type"] = "application/json"
            try:
                client.request(method, path, json.dumps(body) if body is not None else None, values)
                response = client.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                client.close()

        try:
            deadline = time.monotonic() + 5
            while not front.exists():
                assert process.poll() is None, process.communicate()[1].decode()
                assert time.monotonic() < deadline
                time.sleep(.02)
            assert get("/utilization")[0] == 308
            assert get("/auth/check")[0] == 404  # internal only
            assert get("/utilization/")[0] == 302
            for path in ("status", "files", "files/" + "c" * 32):
                status, _, data = get("/utilization/api/" + path)
                assert status == 401 and json.loads(data)["login_url"] == "/login"
            assert owner.read().phase is SessionPhase.IDLE
            status, _, html = get("/utilization/", cookie="valid")
            assert status == 200 and b"<title>Utilization</title>" in html
            csrf = re.search(rb'name="utilization-csrf" content="([^"]+)"', html)[1].decode()
            controls = {"Origin": "https://wlanpi-r5.local", "X-Utilization-CSRF": csrf}
            assert get("/utilization/assets/utilization.js", cookie="valid")[0] == 200
            assert get("/utilization/api/session/start", cookie="valid", method="POST",
                       body={"band": "2.4", "channel": "1"}, headers={**controls, "Origin": "https://evil.example"})[0] == 403
            status, _, data = get("/utilization/api/session/start", cookie="valid", method="POST",
                body={"band": "2.4", "channel": "1", "logging_enabled": True}, headers=controls)
            assert status == 202, data
            identifier = json.loads(data)["session_id"]
            initial = until(owner, lambda pub: pub.logging.active and bool(pub.completed_stats))
            for _ in range(3):
                assert get("/utilization/", cookie="valid")[0] == 200
                status, _, data = get("/utilization/api/status", cookie="valid")
                assert status == 200 and json.loads(data)["publication"]["session_id"] == identifier
            assert get("/utilization/api/logging", cookie="valid", method="POST",
                body={"session_id": identifier, "enabled": False}, headers=controls)[0] == 202
            until(owner, lambda pub: not pub.logging.active and bool(pub.closed_logs))
            status, _, data = get("/utilization/api/files", cookie="valid")
            assert status == 200
            file_id = next(item["id"] for item in json.loads(data)["files"] if item["name"].endswith(".csv"))
            status, headers, content = get("/utilization/api/files/" + file_id, cookie="valid")
            assert status == 200 and "attachment;" in headers["Content-Disposition"] and b"retry_percent" in content
            clock[0] = 101  # Expired platform cookie; all API endpoints deny.
            assert get("/utilization/api/status", cookie="valid")[0] == 401
            assert get("/utilization/api/files/" + file_id, cookie="valid")[0] == 401
            assert get("/utilization/api/session/stop", cookie="valid", method="POST",
                body={"session_id": identifier}, headers={**controls, "X-Utilization-Proxy-Token": TOKEN})[0] == 401
            assert owner.read().phase is SessionPhase.RUNNING
            unavailable[0] = True
            assert get("/utilization/api/status", cookie="valid")[0] == 500
            unavailable[0] = False
            sessions["renewed"] = 1000
            status, _, data = get("/utilization/api/status", cookie="renewed")
            assert status == 200 and json.loads(data)["publication"]["session_id"] == identifier
            assert owner.read().snapshot == initial.snapshot
            del sessions["renewed"]  # Logout/revocation must not be cached.
            assert get("/utilization/api/status", cookie="renewed")[0] == 401
            sessions["final"] = 1000
            assert get("/utilization/api/session/stop", cookie="final", method="POST",
                body={"session_id": identifier}, headers=controls)[0] == 202
            until(owner, lambda pub: pub.phase is SessionPhase.STOPPED)
        finally:
            process.terminate()
            process.communicate(timeout=5)
            close_server(app_server)
            close_server(auth_server)
