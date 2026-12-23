"""
Tests de l'API cloudflare-manager.
Utilise un config.yml temporaire et des mocks pour systemctl.
"""
import base64
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
import tempfile
import pytest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Setup environnement de test avant import des modules
# ---------------------------------------------------------------------------
TEMP_DIR = tempfile.mkdtemp()
CONFIG_YML  = os.path.join(TEMP_DIR, "config.yml")
KEYS_FILE   = os.path.join(TEMP_DIR, "keys.json")
BAK_DIR     = os.path.join(TEMP_DIR, "backups")

ENV_FILE    = os.path.join(TEMP_DIR, ".env")

os.environ["ENV_FILE"]    = ENV_FILE
os.environ["GIT_KEY_FILE"] = os.path.join(TEMP_DIR, "git_key")
os.environ["GIT_SYNC_DIR"] = os.path.join(TEMP_DIR, "git")
os.environ["CONFIG_YML"]  = CONFIG_YML
os.environ["KEYS_FILE"]   = KEYS_FILE
os.environ["BAK_DIR"]     = BAK_DIR
os.environ["BAK_RETENTION_DAYS"] = "30"
os.environ["API_PORT"]    = "8000"
os.environ["CLOUDFLARED_SVC"] = "cloudflared"
os.environ["TESTING"]     = "1"

# Config.yml initial
INITIAL_CONFIG = """tunnel: test-tunnel-id
credentials-file: /root/.cloudflared/test-tunnel-id.json
ingress:
  - hostname: existing.yoops.org
    service: http://192.168.10.10:3000
  - service: http_status:404
"""

# API key de test
TEST_KEY   = "test-api-key-1234"
TEST_LABEL = "test-client"

def _reset_state():
    """Réinitialise config.yml et keys.json avant chaque test."""
    os.makedirs(BAK_DIR, exist_ok=True)
    with open(CONFIG_YML, "w") as f:
        f.write(INITIAL_CONFIG)
    with open(KEYS_FILE, "w") as f:
        json.dump([{"key": TEST_KEY, "label": TEST_LABEL, "active": True}], f)

# Import après setup des env vars
import importlib, config as cfg
importlib.reload(cfg)

import admin
import gitsync
import totp
import ingress
import ui
from main import app

client = TestClient(app)
AUTH   = {"Authorization": f"Bearer {TEST_KEY}"}
LOCAL  = {"x-forwarded-for": "127.0.0.1"}


REAL_VALIDATE = ingress._validate_config
REAL_CHECK_TARGET = ingress._check_target


@pytest.fixture(autouse=True)
def no_external_checks(monkeypatch):
    """Ni binaire cloudflared ni réseau, sauf dans les tests qui les réactivent."""
    monkeypatch.setattr(ingress, "_validate_config", lambda path: None)
    monkeypatch.setattr(ingress, "_check_target", lambda service: None)
    monkeypatch.setattr(ingress, "RESTART_CHECK_DELAY", 0)


def mock_restart():
    """Mock systemctl restart — ne fait rien."""
    pass


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def test_no_auth_returns_401():
    _reset_state()
    r = client.get("/ingress")
    assert r.status_code == 401


def test_invalid_key_returns_401():
    _reset_state()
    r = client.get("/ingress", headers={"Authorization": "Bearer wrong-key"})
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# GET /ingress
# ---------------------------------------------------------------------------

def test_list_ingress():
    _reset_state()
    r = client.get("/ingress", headers=AUTH)
    assert r.status_code == 200
    data = r.json()
    assert "ingress" in data
    assert len(data["ingress"]) == 2  # 1 règle + catch-all


def test_get_existing_rule():
    _reset_state()
    r = client.get("/ingress/existing.yoops.org", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["hostname"] == "existing.yoops.org"
    assert r.json()["service"] == "http://192.168.10.10:3000"


def test_get_unknown_rule_returns_404():
    _reset_state()
    r = client.get("/ingress/unknown.yoops.org", headers=AUTH)
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# POST /ingress
# ---------------------------------------------------------------------------

def test_add_rule():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.post("/ingress", headers=AUTH, json={
            "hostname": "new.yoops.org",
            "service": "http://192.168.10.20:8080"
        })
    assert r.status_code == 201
    assert r.json()["hostname"] == "new.yoops.org"

    # Vérifie que la règle est bien dans le fichier
    r2 = client.get("/ingress/new.yoops.org", headers=AUTH)
    assert r2.status_code == 200


def test_add_rule_with_origin_request():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.post("/ingress", headers=AUTH, json={
            "hostname": "secure.yoops.org",
            "service": "https://192.168.10.30:8443",
            "originRequest": {
                "noTLSVerify": True,
                "connectTimeout": "10s"
            }
        })
    assert r.status_code == 201
    data = r.json()
    assert data["originRequest"]["noTLSVerify"] is True
    assert data["originRequest"]["connectTimeout"] == "10s"


def test_add_rule_null_properties_excluded():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.post("/ingress", headers=AUTH, json={
            "hostname": "minimal.yoops.org",
            "service": "http://192.168.10.40:9000",
            "path": None,
            "originRequest": None
        })
    assert r.status_code == 201
    data = r.json()
    assert "path" not in data
    assert "originRequest" not in data


def test_add_duplicate_rule_returns_409():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.post("/ingress", headers=AUTH, json={
            "hostname": "existing.yoops.org",
            "service": "http://192.168.10.10:3000"
        })
    assert r.status_code == 409


def test_catchall_always_last():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        client.post("/ingress", headers=AUTH, json={
            "hostname": "a.yoops.org",
            "service": "http://192.168.10.50:1000"
        })
        client.post("/ingress", headers=AUTH, json={
            "hostname": "b.yoops.org",
            "service": "http://192.168.10.51:2000"
        })

    r = client.get("/ingress", headers=AUTH)
    rules = r.json()["ingress"]
    last = rules[-1]
    assert "hostname" not in last, "Le catch-all doit toujours être en dernière position"


# ---------------------------------------------------------------------------
# PUT /ingress
# ---------------------------------------------------------------------------

def test_update_rule():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.put("/ingress/existing.yoops.org", headers=AUTH, json={
            "hostname": "existing.yoops.org",
            "service": "http://192.168.10.10:9999"
        })
    assert r.status_code == 200
    assert r.json()["service"] == "http://192.168.10.10:9999"


def test_update_unknown_rule_returns_404():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.put("/ingress/ghost.yoops.org", headers=AUTH, json={
            "hostname": "ghost.yoops.org",
            "service": "http://192.168.10.99:1234"
        })
    assert r.status_code == 404


def test_update_removes_absent_properties():
    """Un PUT sans originRequest doit supprimer originRequest si présent."""
    _reset_state()
    # D'abord on ajoute une règle avec originRequest
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        client.post("/ingress", headers=AUTH, json={
            "hostname": "tls.yoops.org",
            "service": "https://192.168.10.60:443",
            "originRequest": {"noTLSVerify": True}
        })
        # Puis on la met à jour sans originRequest
        r = client.put("/ingress/tls.yoops.org", headers=AUTH, json={
            "hostname": "tls.yoops.org",
            "service": "https://192.168.10.60:443"
        })
    assert r.status_code == 200
    assert "originRequest" not in r.json()


# ---------------------------------------------------------------------------
# DELETE /ingress
# ---------------------------------------------------------------------------

def test_delete_rule():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.delete("/ingress/existing.yoops.org", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["deleted"] == "existing.yoops.org"

    r2 = client.get("/ingress/existing.yoops.org", headers=AUTH)
    assert r2.status_code == 404


def test_delete_unknown_rule_returns_404():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        r = client.delete("/ingress/ghost.yoops.org", headers=AUTH)
    assert r.status_code == 404


def test_delete_preserves_catchall():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        client.delete("/ingress/existing.yoops.org", headers=AUTH)

    r = client.get("/ingress", headers=AUTH)
    rules = r.json()["ingress"]
    last = rules[-1]
    assert "hostname" not in last


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------

def test_backup_created_on_add():
    _reset_state()
    with patch("ingress._restart_cloudflared", side_effect=mock_restart):
        client.post("/ingress", headers=AUTH, json={
            "hostname": "bak-test.yoops.org",
            "service": "http://192.168.10.70:5000"
        })
    baks = [f for f in os.listdir(BAK_DIR) if f.endswith(".bak")]
    assert len(baks) >= 1


# ---------------------------------------------------------------------------
# Admin — localhost only
# ---------------------------------------------------------------------------

def test_admin_list_keys_localhost():
    _reset_state()
    r = client.get("/admin/keys")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    # Les clés ne sont pas exposées
    for entry in data:
        assert "key" not in entry


def test_admin_create_key_localhost():
    _reset_state()
    r = client.post("/admin/keys", json={"label": "new-client"})
    assert r.status_code == 200
    data = r.json()
    assert "key" in data
    assert data["label"] == "new-client"
    assert data["active"] is True


def test_admin_create_duplicate_key_returns_409():
    _reset_state()
    client.post("/admin/keys", json={"label": "dup-client"})
    r = client.post("/admin/keys", json={"label": "dup-client"})
    assert r.status_code == 409


def test_admin_delete_key():
    _reset_state()
    client.post("/admin/keys", json={"label": "to-delete"})
    r = client.delete("/admin/keys/to-delete")
    assert r.status_code == 200


def test_admin_deactivate_and_activate_key():
    _reset_state()
    client.post("/admin/keys", json={"label": "toggle-client"})

    r = client.patch("/admin/keys/toggle-client/deactivate")
    assert r.status_code == 200
    assert r.json()["active"] is False

    # La clé désactivée ne doit plus authentifier
    with open(KEYS_FILE) as f:
        keys = json.load(f)
    toggle_key = next(k["key"] for k in keys if k["label"] == "toggle-client")
    r2 = client.get("/ingress", headers={"Authorization": f"Bearer {toggle_key}"})
    assert r2.status_code == 401

    r3 = client.patch("/admin/keys/toggle-client/activate")
    assert r3.status_code == 200
    assert r3.json()["active"] is True


# ---------------------------------------------------------------------------
# Ordre des règles
# ---------------------------------------------------------------------------

WILDCARD_CONFIG = """tunnel: test-tunnel-id
ingress:
  - hostname: vpn.yoops.org
    service: http://192.168.10.1:8090
  - hostname: "*.yoops.org"
    service: http://192.168.10.164:80
  - service: http_status:404
"""


def _write(content):
    _reset_state()
    with open(CONFIG_YML, "w") as f:
        f.write(content)


def _read():
    with open(CONFIG_YML) as f:
        return f.read()


def _hostnames():
    rules = client.get("/ingress", headers=AUTH).json()["ingress"]
    return [r.get("hostname") for r in rules]


def _post(hostname, service="http://192.168.10.20:8080", query=""):
    return client.post(f"/ingress{query}", headers=AUTH,
                       json={"hostname": hostname, "service": service})


@pytest.mark.parametrize("hostname, expected", [
    ("new.yoops.org", ["vpn.yoops.org", "new.yoops.org", "*.yoops.org", None]),
    ("*.dev.yoops.org", ["vpn.yoops.org", "*.dev.yoops.org", "*.yoops.org", None]),
    ("app.other.org", ["vpn.yoops.org", "*.yoops.org", "app.other.org", None]),
    ("*.org", ["vpn.yoops.org", "*.yoops.org", "*.org", None]),
])
def test_new_rule_is_never_masked(hostname, expected):
    _write(WILDCARD_CONFIG)
    with patch("ingress._restart_cloudflared"):
        assert _post(hostname).status_code == 201
    assert _hostnames() == expected


# ---------------------------------------------------------------------------
# Vérifications avant écriture
# ---------------------------------------------------------------------------

def _closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_unreachable_target_is_refused_unless_forced(monkeypatch):
    _write(WILDCARD_CONFIG)
    monkeypatch.setattr(ingress, "_check_target", REAL_CHECK_TARGET)
    service = f"http://127.0.0.1:{_closed_port()}"
    with patch("ingress._restart_cloudflared") as restart:
        assert _post("new.yoops.org", service).status_code == 422
        r = client.put("/ingress/*.yoops.org", headers=AUTH, json={"service": service})
        assert r.status_code == 422
        restart.assert_not_called()
        assert _read() == WILDCARD_CONFIG
        assert _post("new.yoops.org", service, "?force=true").status_code == 201


def test_reachable_target_is_accepted(monkeypatch):
    _write(WILDCARD_CONFIG)
    monkeypatch.setattr(ingress, "_check_target", REAL_CHECK_TARGET)
    with socket.create_server(("127.0.0.1", 0)) as server:
        service = f"http://127.0.0.1:{server.getsockname()[1]}"
        with patch("ingress._restart_cloudflared"):
            assert _post("new.yoops.org", service).status_code == 201


def test_service_without_network_target_is_accepted():
    REAL_CHECK_TARGET("http_status:404")
    REAL_CHECK_TARGET("unix:/run/app.sock")


@pytest.mark.skipif(not shutil.which("cloudflared"), reason="cloudflared absent")
def test_config_is_validated_by_cloudflared(monkeypatch):
    _write(WILDCARD_CONFIG)
    monkeypatch.setattr(ingress, "_validate_config", REAL_VALIDATE)
    with patch("ingress._restart_cloudflared"):
        assert _post("bad.yoops.org", "192.168.10.20:8080").status_code == 422
        assert client.post("/ingress", headers=AUTH,
                           json={"hostname": "x.yoops.org"}).status_code == 422
        assert _read() == WILDCARD_CONFIG
        assert _post("good.yoops.org").status_code == 201


def test_missing_cloudflared_binary_writes_nothing(monkeypatch):
    _write(WILDCARD_CONFIG)
    monkeypatch.setattr(ingress, "_validate_config", REAL_VALIDATE)
    monkeypatch.setattr(ingress, "CLOUDFLARED_BIN", "/nonexistent/cloudflared")
    r = _post("new.yoops.org")
    assert r.status_code == 500
    assert "CLOUDFLARED_BIN" in r.json()["detail"]
    assert _read() == WILDCARD_CONFIG
    assert not [f for f in os.listdir(TEMP_DIR) if f.endswith(".tmp")]


# ---------------------------------------------------------------------------
# Retour arrière
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("failing", ["restart", "is-active"])
def test_failed_restart_restores_previous_config(failing):
    _write(WILDCARD_CONFIG)
    # Config ancienne : son backup ne doit pas être purgé avant le retour arrière
    os.utime(CONFIG_YML, (0, 0))
    calls = []

    def systemctl(cmd, **kwargs):
        calls.append(cmd[1])
        failed = cmd[1] == failing and calls.count(failing) == 1
        return MagicMock(returncode=int(failed), stdout="failed", stderr="boom")

    with patch("ingress.subprocess.run", side_effect=systemctl):
        r = _post("new.yoops.org")
    assert r.status_code == 500
    assert "Previous config restored" in r.json()["detail"]
    assert _read() == WILDCARD_CONFIG
    # Chaque redémarrage, retour arrière compris, suit directement un test de la config
    assert calls.count("restart") == 2
    assert all(calls[i - 1] == "tunnel" for i, c in enumerate(calls) if c == "restart")


@pytest.mark.parametrize("valid_tests, restarts, detail", [
    (0, 0, "Previous config restored"),   # la nouvelle config échoue au test
    (1, 1, "still fails"),                # l'ancienne échoue au test du retour arrière
])
def test_no_restart_when_the_config_test_fails(valid_tests, restarts, detail):
    _write(WILDCARD_CONFIG)
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd[1])
        failed = cmd[1] == "restart" or calls.count("tunnel") > valid_tests
        return MagicMock(returncode=int(failed), stdout="", stderr="boom")

    with patch("ingress.subprocess.run", side_effect=run):
        r = _post("new.yoops.org")
    assert r.status_code == 500
    assert detail in r.json()["detail"] and "was not restarted" in r.json()["detail"]
    assert calls.count("restart") == restarts
    assert _read() == WILDCARD_CONFIG


# ---------------------------------------------------------------------------
# Page web
# ---------------------------------------------------------------------------

PAGE = {"X-Requested-With": "cloudflare-manager"}
ACCOUNT = {"username": "gael", "password": "un-mot-de-passe'#$"}


@pytest.fixture
def web():
    """Navigateur neuf sur une installation sans compte."""
    _write(WILDCARD_CONFIG)
    with open(ENV_FILE, "w") as f:
        f.write("API_PORT=8000")
    ui._sessions.clear()
    ui._failures.clear()
    return TestClient(app, headers=PAGE)


def test_first_connection_stores_account_in_env(web):
    assert web.get("/ui").status_code == 200
    assert web.get("/ui/static/ui.js").status_code == 200
    assert web.get("/ui/api/state").json() == {"configured": False, "authenticated": False}
    assert web.post("/ui/api/setup", json=ACCOUNT).status_code == 200
    assert web.get("/ui/api/state").json() == {"configured": True, "authenticated": True}
    with open(ENV_FILE) as f:
        env = f.read()
    assert "API_PORT=8000\n" in env
    assert "UI_USER='gael'" in env
    assert ACCOUNT["password"] not in env
    # Un second visiteur ne peut pas remplacer le compte
    assert web.post("/ui/api/setup", json=ACCOUNT).status_code == 409


def test_login_and_logout(web):
    web.post("/ui/api/setup", json=ACCOUNT)
    web.post("/ui/api/logout")
    assert web.get("/ui/api/config").status_code == 401
    assert web.post("/ui/api/login", json={**ACCOUNT, "password": "faux"}).status_code == 401
    assert web.post("/ui/api/login", json={**ACCOUNT, "username": "autre"}).status_code == 401
    assert web.post("/ui/api/login", json=ACCOUNT).status_code == 200
    assert web.get("/ui/api/config").json()["raw"] == WILDCARD_CONFIG


def test_login_before_setup_is_refused(web):
    assert web.post("/ui/api/login", json=ACCOUNT).status_code == 401


def test_login_is_blocked_after_too_many_failures(web):
    web.post("/ui/api/setup", json=ACCOUNT)
    for _ in range(ui.MAX_FAILURES):
        assert web.post("/ui/api/login", json={**ACCOUNT, "password": "x"}).status_code == 401
    assert web.post("/ui/api/login", json=ACCOUNT).status_code == 429


def test_expired_session_is_refused(web):
    web.post("/ui/api/setup", json=ACCOUNT)
    for token in ui._sessions:
        ui._sessions[token] = 0
    assert web.get("/ui/api/config").status_code == 401


def test_add_rule_from_page(web):
    rule = {"hostname": "new.yoops.org", "service": "https://192.168.10.20:8443",
            "path": "", "no_tls_verify": True}
    assert web.post("/ui/api/rules", json=rule).status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    with patch("ingress._restart_cloudflared"):
        r = web.post("/ui/api/rules", json=rule)
        assert web.post("/ui/api/rules", json=rule).status_code == 409
    assert r.status_code == 201
    assert r.json() == {"hostname": "new.yoops.org", "service": "https://192.168.10.20:8443",
                        "originRequest": {"noTLSVerify": True}}
    assert _hostnames() == ["vpn.yoops.org", "new.yoops.org", "*.yoops.org", None]


def test_forged_request_is_refused(web):
    web.post("/ui/api/setup", json=ACCOUNT)
    r = web.post("/ui/api/rules", json={"hostname": "a.b", "service": "http://c"},
                 headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_setup_and_admin_are_refused_through_tunnel(web):
    tunnel = {"CF-Connecting-IP": "203.0.113.5"}
    assert web.post("/ui/api/setup", json=ACCOUNT, headers=tunnel).status_code == 403
    assert web.get("/admin/keys", headers=tunnel).status_code == 403


@pytest.mark.skipif(not shutil.which("cloudflared"), reason="cloudflared absent")
def test_check_button_runs_cloudflared(web):
    assert web.post("/ui/api/check").status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    r = web.post("/ui/api/check").json()
    assert r["valid"] is True and "OK" in r["output"]
    broken = WILDCARD_CONFIG.replace("  - service: http_status:404\n", "")
    with open(CONFIG_YML, "w") as f:
        f.write(broken)
    r = web.post("/ui/api/check").json()
    assert r["valid"] is False and "last ingress rule" in r["output"]
    assert _read() == broken


def test_every_change_keeps_its_own_backup():
    _write(WILDCARD_CONFIG)
    before = set(os.listdir(BAK_DIR))
    with patch("ingress._restart_cloudflared"):
        _post("a.yoops.org")
        client.put("/ingress/a.yoops.org", headers=AUTH, json={"service": "http://c:1"})
        client.delete("/ingress/a.yoops.org", headers=AUTH)
    assert len(set(os.listdir(BAK_DIR)) - before) == 3


# ---------------------------------------------------------------------------
# Clés d'API : durée et création depuis la page
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("start, months, expected", [
    ("2026-12-23", 3, "2027-03-23"),
    ("2026-11-30", 3, "2027-02-28"),
    ("2026-06-30", 6, "2026-12-30"),
    ("2028-02-29", 12, "2029-02-28"),
])
def test_add_months(start, months, expected):
    assert admin._add_months(datetime.fromisoformat(start), months).date().isoformat() == expected


@pytest.mark.parametrize("duration", ["3m", "6m", "1y", "infinite"])
def test_create_key_from_page(web, duration):
    body = {"label": "agflow", "duration": duration, "rights": ["read"]}
    assert web.post("/ui/api/keys", json=body).status_code == 401
    assert web.get("/ui/api/keys").status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    r = web.post("/ui/api/keys", json=body)
    assert r.status_code == 201
    key = r.json()["key"]
    assert str(uuid.UUID(key)) == key
    assert (r.json()["expires_at"] is None) == (duration == "infinite")
    assert client.get("/ingress", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    # Ni doublon, ni valeur de clé dans la liste
    assert web.post("/ui/api/keys", json=body).status_code == 409
    assert key not in web.get("/ui/api/keys").text


def test_invalid_key_request_is_refused(web):
    web.post("/ui/api/setup", json=ACCOUNT)
    assert web.post("/ui/api/keys", json={"label": "a", "duration": "2m", "rights": ["read"]}).status_code == 422
    assert web.post("/ui/api/keys", json={"label": "a/b", "duration": "3m", "rights": ["read"]}).status_code == 422
    for rights in ([], ["admin"], None):
        assert web.post("/ui/api/keys", json={"label": "a", "duration": "3m", "rights": rights}).status_code == 422
        if rights is not None:
            assert client.post("/admin/keys", json={"label": "a", "rights": rights}).status_code == 400


def test_expired_key_is_refused(web):
    now = datetime.now(timezone.utc)
    for label, delta in (("old", -1), ("fresh", 1)):
        with open(KEYS_FILE, "w") as f:
            json.dump([{"key": "k", "label": label, "active": True,
                        "expires_at": (now + timedelta(minutes=delta)).isoformat()}], f)
        r = client.get("/ingress", headers={"Authorization": "Bearer k"})
        assert r.status_code == (401 if label == "old" else 200)
        assert client.get("/admin/keys").json()[0]["expired"] is (label == "old")


# ---------------------------------------------------------------------------
# Suppression depuis la page
# ---------------------------------------------------------------------------

def test_delete_key_from_page(web):
    assert web.delete("/ui/api/keys/agflow").status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    key = web.post("/ui/api/keys", json={"label": "agflow", "duration": "3m", "rights": ["read"]}).json()["key"]
    assert web.delete("/ui/api/keys/agflow").status_code == 200
    assert client.get("/ingress", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert client.get("/ingress", headers=AUTH).status_code == 200
    assert web.delete("/ui/api/keys/agflow").status_code == 404


def test_delete_rule_from_page(web):
    assert web.delete("/ui/api/rules/vpn.yoops.org").status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    with patch("ingress._restart_cloudflared"):
        assert web.delete("/ui/api/rules/%2A.yoops.org").status_code == 200
        assert web.delete("/ui/api/rules/%2A.yoops.org").status_code == 404
    assert _hostnames() == ["vpn.yoops.org", None]


def test_delete_targets_the_right_path(web):
    """Deux règles pour la même adresse : seule celle demandée disparaît."""
    api_rule = '  - hostname: vpn.yoops.org\n    path: ^/api\n    service: http://192.168.10.2:80\n'
    with open(CONFIG_YML, "w") as f:
        f.write(WILDCARD_CONFIG.replace("ingress:\n", "ingress:\n" + api_rule))
    web.post("/ui/api/setup", json=ACCOUNT)
    with patch("ingress._restart_cloudflared"):
        r = web.delete("/ui/api/rules/vpn.yoops.org", params={"path": ""})
        assert r.json()["service"] == "http://192.168.10.1:8090"
        r = web.delete("/ui/api/rules/vpn.yoops.org", params={"path": "^/api"})
        assert r.json()["service"] == "http://192.168.10.2:80"


# ---------------------------------------------------------------------------
# Copie sur Git
# ---------------------------------------------------------------------------

def _git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _flush():
    gitsync._worker.submit(lambda: None).result()


@pytest.fixture
def remote(web, tmp_path):
    """Dépôt distant local, vide et déjà configuré."""
    shutil.rmtree(gitsync.GIT_SYNC_DIR, ignore_errors=True)
    gitsync._error = None
    path = str(tmp_path / "remote.git")
    _git("init", "-q", "--bare", "-b", "main", path)
    web.post("/ui/api/setup", json=ACCOUNT)
    with open(ENV_FILE, "a") as f:
        f.write(f"GIT_REPO='{path}'\n")
    yield path
    _flush()


def _log(remote):
    return _git("-C", remote, "log", "--format=%s", "main").splitlines()


def test_each_successful_change_is_pushed(web, remote):
    with patch("ingress._restart_cloudflared"):
        _post("a.yoops.org")
        client.put("/ingress/a.yoops.org", headers=AUTH, json={"service": "http://c:1"})
        web.delete("/ui/api/rules/a.yoops.org")
    _flush()
    assert _log(remote) == ["Suppression de a.yoops.org", "Modification de a.yoops.org",
                            "Ajout de a.yoops.org"]
    assert _git("-C", remote, "show", "main:config.yml") == _read()
    assert _git("-C", remote, "ls-tree", "--name-only", "main").split() == ["config.yml"]
    state = web.get("/ui/api/git").json()
    assert state["last"]["message"] == "Suppression de a.yoops.org"
    assert state["error"] is None and state["pending"] is False


def test_failed_restart_pushes_nothing(web, remote):
    with patch("ingress._restart_cloudflared", side_effect=[RuntimeError("boom"), None]):
        assert _post("a.yoops.org").status_code == 500
    _flush()
    assert not os.path.exists(gitsync.GIT_SYNC_DIR)


def test_unreachable_remote_keeps_the_change_and_catches_up(web, remote):
    os.rename(remote, remote + ".off")
    with patch("ingress._restart_cloudflared"):
        assert _post("a.yoops.org").status_code == 201
        _flush()
        assert web.get("/ui/api/git").json()["error"]
        os.rename(remote + ".off", remote)
        assert _post("b.yoops.org").status_code == 201
    _flush()
    assert web.get("/ui/api/git").json()["error"] is None
    assert _log(remote) == ["Ajout de b.yoops.org", "Ajout de a.yoops.org"]


def test_push_keeps_what_is_already_in_the_repository(web, remote, tmp_path):
    def edit_elsewhere(name):
        clone = str(tmp_path / name)
        _git("clone", "-q", remote, clone)
        with open(os.path.join(clone, name), "w") as f:
            f.write("x")
        _git("-C", clone, "add", ".")
        _git("-C", clone, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
        _git("-C", clone, "push", "-q", "origin", "HEAD:main")

    edit_elsewhere("README.md")
    web.post("/ui/api/git/push")
    _flush()
    edit_elsewhere("NOTES.md")
    with patch("ingress._restart_cloudflared"):
        _post("a.yoops.org")
    _flush()
    assert _log(remote) == ["Ajout de a.yoops.org", "NOTES.md", "Envoi manuel", "README.md"]


def test_nothing_happens_without_repository(web):
    with patch("gitsync._push") as push, patch("ingress._restart_cloudflared"):
        assert _post("a.yoops.org").status_code == 201
        _flush()
        push.assert_not_called()


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="ssh-keygen absent")
def test_configure_from_page(web):
    body = {"repo": "https://github.com/nom/cloudflare-config"}
    assert web.post("/ui/api/git", json=body).status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    with patch("gitsync._refuse_public"):
        first = web.post("/ui/api/git", json=body).json()
        second = web.post("/ui/api/git", json=body).json()
    assert first["repo"] == "git@github.com:nom/cloudflare-config.git"
    assert first["keys_url"] == "https://github.com/nom/cloudflare-config/settings/keys/new"
    assert first["public_key"].startswith("ssh-ed25519 ")
    assert second["public_key"] == first["public_key"]
    assert os.stat(gitsync.GIT_KEY_FILE).st_mode & 0o077 == 0
    for bad in ("--upload-pack=x", "git@-oProxyCommand=x:a/b", "/tmp/x", "ext::sh -c x"):
        assert web.post("/ui/api/git", json={"repo": bad}).status_code == 422


def test_public_repository_is_refused():
    with patch("gitsync.urllib.request.urlopen") as urlopen:
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"private": false}'
        with pytest.raises(gitsync.GitSyncError, match="public"):
            gitsync._refuse_public("git@github.com:nom/depot.git")


# ---------------------------------------------------------------------------
# TOTP
# ---------------------------------------------------------------------------

def _now_step():
    return int(time.time()) // totp.STEP


@pytest.fixture
def clock(monkeypatch):
    """Horloge figée au début d'un pas, que les tests avancent."""
    now = [float(1_900_000_000 // totp.STEP * totp.STEP)]
    monkeypatch.setattr(totp.time, "time", lambda: now[0])
    return now


@pytest.fixture
def secret(web, clock, monkeypatch):
    """TOTP initialisé depuis la page, prêt pour un premier code."""
    monkeypatch.setattr(totp, "_last_step", -1)
    monkeypatch.setattr(totp, "_failures", (0, 0.0))
    totp._tokens.clear()
    web.post("/ui/api/setup", json=ACCOUNT)
    value = web.post("/ui/api/totp/setup").json()["secret"]
    r = web.post("/ui/api/totp/confirm", json={"code": totp._code(value, _now_step())})
    assert r.status_code == 200
    clock[0] += totp.STEP
    return value


def _exchange(code):
    return client.post("/auth/totp", json={"code": code})


@pytest.mark.parametrize("moment, code", [
    (59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130"),
])
def test_totp_matches_rfc_6238(moment, code):
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp._code(secret, moment // 30) == code


def test_agent_adds_a_rule_with_a_code(secret, clock):
    code = totp._code(secret, _now_step())
    r = _exchange(f"{code[:3]} {code[3:]}")
    assert r.status_code == 200 and r.json()["expires_in"] == 600
    bearer = {"Authorization": f"Bearer {r.json()['token']}"}
    with patch("ingress._restart_cloudflared"):
        r = client.post("/ingress", headers=bearer,
                        json={"hostname": "agent.yoops.org", "service": "http://c:1"})
    assert r.status_code == 201
    clock[0] += 599
    assert client.get("/ingress", headers=bearer).status_code == 200
    clock[0] += 1
    assert client.get("/ingress", headers=bearer).status_code == 401


def test_token_does_not_open_the_page(secret):
    token = _exchange(totp._code(secret, _now_step())).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/ui/api/keys", headers=bearer).status_code == 401
    assert client.get("/ui/api/totp", headers=bearer).status_code == 401


def test_code_is_single_use_and_expires(secret, clock):
    code = totp._code(secret, _now_step())
    clock[0] += 2 * totp.STEP
    assert _exchange(code).status_code == 200
    assert _exchange(code).status_code == 401
    code = totp._code(secret, _now_step())
    clock[0] += 3 * totp.STEP
    assert _exchange(code).status_code == 401


def test_exchange_is_blocked_after_too_many_failures(secret, clock):
    for code in ("abc", "é", "", "000", "0" * 50):
        assert _exchange(code).status_code == 401
    r = _exchange(totp._code(secret, _now_step()))
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    clock[0] += totp.LOCKOUT + 1
    assert _exchange(totp._code(secret, _now_step())).status_code == 200


def test_reset_replaces_the_secret_only_once_confirmed(web, secret, clock):
    token = _exchange(totp._code(secret, _now_step())).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    new = web.post("/ui/api/totp/setup").json()["secret"]
    assert web.post("/ui/api/totp/confirm", json={"code": "000"}).status_code == 422
    clock[0] += totp.STEP
    assert _exchange(totp._code(secret, _now_step())).status_code == 200
    assert client.get("/ingress", headers=bearer).status_code == 200
    assert web.post("/ui/api/totp/confirm",
                    json={"code": totp._code(new, _now_step())}).status_code == 200
    assert client.get("/ingress", headers=bearer).status_code == 401
    clock[0] += totp.STEP
    assert _exchange(totp._code(secret, _now_step())).status_code == 401
    assert _exchange(totp._code(new, _now_step())).status_code == 200


def test_totp_setup_requires_a_session(web):
    assert web.get("/ui/api/totp").status_code == 401
    assert web.post("/ui/api/totp/setup").status_code == 401
    assert web.post("/ui/api/totp/confirm", json={"code": "1"}).status_code == 401


def test_exchange_without_setup_is_refused(web, monkeypatch):
    monkeypatch.setattr(totp, "_failures", (0, 0.0))
    assert _exchange("123456").status_code == 401


# ---------------------------------------------------------------------------
# Droits des clés
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("right", ["read", "add", "update", "delete"])
def test_key_can_only_do_what_its_rights_allow(web, right):
    web.post("/ui/api/setup", json=ACCOUNT)
    r = web.post("/ui/api/keys", json={"label": "limited", "duration": "3m", "rights": [right]})
    assert r.json()["rights"] == [right]
    with open(KEYS_FILE) as f:
        assert json.load(f)[-1]["rights"] == [right]
    bearer = {"Authorization": f"Bearer {r.json()['key']}"}
    rule = {"hostname": "vpn.yoops.org", "service": "http://b:1"}
    with patch("ingress._restart_cloudflared"):
        allowed = {
            "read": client.get("/ingress", headers=bearer).status_code == 200,
            "add": client.post("/ingress", headers=bearer,
                               json={"hostname": "n.yoops.org", "service": "http://b:1"}).status_code == 201,
            "update": client.put("/ingress/vpn.yoops.org", headers=bearer, json=rule).status_code == 200,
            "delete": client.delete("/ingress/vpn.yoops.org", headers=bearer).status_code == 200,
        }
        refused = client.get("/ingress/vpn.yoops.org", headers=bearer)
    assert allowed == {name: name == right for name in allowed}
    if right != "read":
        assert refused.status_code == 403 and "read" in refused.json()["detail"]


def test_older_key_keeps_every_right(web):
    """Les clés de keys.json créées avant les droits n'ont pas ce champ."""
    with patch("ingress._restart_cloudflared"):
        assert client.delete("/ingress/vpn.yoops.org", headers=AUTH).status_code == 200
    assert client.get("/admin/keys").json()[0]["rights"] == ["read", "add", "update", "delete"]


# ---------------------------------------------------------------------------
# État du tunnel
# ---------------------------------------------------------------------------

def test_service_state(web):
    assert web.get("/ui/api/service").status_code == 401
    web.post("/ui/api/setup", json=ACCOUNT)
    for output, state in (("active\n", "active"), ("failed\n", "failed"), ("", "unknown")):
        with patch("ingress.subprocess.run", return_value=MagicMock(stdout=output)) as run:
            assert web.get("/ui/api/service").json() == {"state": state}
        assert run.call_args.args[0] == ["systemctl", "is-active", "cloudflared"]
    for error in (FileNotFoundError(), subprocess.TimeoutExpired("systemctl", 5)):
        with patch("ingress.subprocess.run", side_effect=error):
            assert web.get("/ui/api/service").json() == {"state": "unknown"}
