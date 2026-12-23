import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import yaml
from datetime import datetime, timedelta
from urllib.parse import urlsplit
import gitsync
from config import (
    CONFIG_YML, BAK_DIR, BAK_RETENTION_DAYS, CLOUDFLARED_SVC, CLOUDFLARED_BIN,
)

# Une seule modification à la fois : lecture, écriture et redémarrage forment un tout.
_lock = threading.Lock()

# Délai avant de vérifier que cloudflared est resté debout après un redémarrage.
RESTART_CHECK_DELAY = 2

PROBE_TIMEOUT = 3
DEFAULT_PORTS = {
    "http": 80, "ws": 80, "https": 443, "wss": 443,
    "ssh": 22, "rdp": 3389, "smb": 445, "tcp": None,
}


class InvalidRuleError(Exception):
    """La règle est refusée ; config.yml n'a pas été modifié."""


class UnreachableTargetError(InvalidRuleError):
    """La cible ne répond pas ; `force` permet de passer outre."""


class NotRestartedError(RuntimeError):
    """Le test de la config a échoué : le service n'a pas été touché."""


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------

def _backup_config():
    os.makedirs(BAK_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    bak_path = os.path.join(BAK_DIR, f"config.yml.{ts}.bak")
    n = 1
    while os.path.exists(bak_path):  # deux modifications dans la même seconde
        n += 1
        bak_path = os.path.join(BAK_DIR, f"config.yml.{ts}-{n}.bak")
    shutil.copy2(CONFIG_YML, bak_path)
    # copy2 reprend la date de l'original : sans ça, le backup d'une config
    # ancienne serait purgé aussitôt créé.
    os.utime(bak_path)
    _purge_old_backups()
    return bak_path


def _purge_old_backups():
    cutoff = datetime.now() - timedelta(days=BAK_RETENTION_DAYS)
    for fname in os.listdir(BAK_DIR):
        if not fname.endswith(".bak"):
            continue
        fpath = os.path.join(BAK_DIR, fname)
        mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
        if mtime < cutoff:
            os.remove(fpath)


# ---------------------------------------------------------------------------
# Lecture / écriture config.yml
# ---------------------------------------------------------------------------

def _read_config() -> dict:
    with open(CONFIG_YML, "r") as f:
        return yaml.safe_load(f) or {}


def _run_validation(path: str) -> tuple[bool, str]:
    """Lance `cloudflared tunnel ingress validate` : (valide ?, sortie de la commande)."""
    try:
        result = subprocess.run(
            [CLOUDFLARED_BIN, "tunnel", "--config", path, "ingress", "validate"],
            capture_output=True, text=True, timeout=15
        )
    except FileNotFoundError:
        raise RuntimeError(
            f"'{CLOUDFLARED_BIN}' not found, cannot validate the config. "
            "Set CLOUDFLARED_BIN in .env."
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("cloudflared validation timed out")
    output = "\n".join(o.strip() for o in (result.stdout, result.stderr) if o.strip())
    return result.returncode == 0, output


def _validate_config(path: str):
    valid, output = _run_validation(path)
    if not valid:
        raise InvalidRuleError(f"Invalid config: {output}")


def _check_target(service: str):
    """Vérifie que la cible accepte les connexions (détecte ex. :800 au lieu de :80)."""
    try:
        url = urlsplit(service)
        host, port = url.hostname, url.port
    except ValueError as e:
        raise InvalidRuleError(f"Invalid service '{service}': {e}")
    if url.scheme not in DEFAULT_PORTS or not host:
        return  # http_status:404, unix:/..., hello_world : rien à joindre
    if port is None:
        port = DEFAULT_PORTS[url.scheme]
    if port is None:
        return
    try:
        socket.create_connection((host, port), timeout=PROBE_TIMEOUT).close()
    except OSError as e:
        raise UnreachableTargetError(
            f"Target {host}:{port} is unreachable ({e}). "
            "Use ?force=true to save the rule anyway."
        )


def _restart_cloudflared():
    """
    Seul endroit qui redémarre le tunnel. La config en place est toujours testée
    juste avant : si le test échoue, le service n'est pas touché.
    """
    try:
        valid, output = _run_validation(CONFIG_YML)
    except RuntimeError as e:
        raise NotRestartedError(f"{CLOUDFLARED_SVC} was not restarted: {e}")
    if not valid:
        raise NotRestartedError(f"{CLOUDFLARED_SVC} was not restarted, invalid config: {output}")
    result = subprocess.run(
        ["systemctl", "restart", CLOUDFLARED_SVC],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"systemctl restart failed: {result.stderr.strip()}")
    # Selon le type d'unité, restart peut réussir alors que le process meurt juste après.
    time.sleep(RESTART_CHECK_DELAY)
    result = subprocess.run(
        ["systemctl", "is-active", CLOUDFLARED_SVC],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{CLOUDFLARED_SVC} is not running after restart: {result.stdout.strip()}"
        )


def service_state() -> str:
    """État systemd du tunnel : active, inactive, failed, activating… ou unknown."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", CLOUDFLARED_SVC],
            capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return result.stdout.strip() or "unknown"


def _read_raw() -> str:
    with open(CONFIG_YML, "r") as f:
        return f.read()


def _apply_config(data: dict, message: str, target: str | None = None):
    """
    Valide, sauvegarde, écrit puis redémarre cloudflared.
    Si le redémarrage échoue, l'ancienne config est restaurée.
    S'il réussit, la nouvelle est envoyée sur Git avec `message`.
    """
    config_path = os.path.realpath(CONFIG_YML)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(config_path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        _validate_config(tmp_path)
        if target is not None:
            _check_target(target)

        bak_path = _backup_config()
        st = os.stat(config_path)
        os.chown(tmp_path, st.st_uid, st.st_gid)
        os.chmod(tmp_path, st.st_mode & 0o7777)
        os.replace(tmp_path, config_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    try:
        _restart_cloudflared()
    except RuntimeError as error:
        shutil.copyfile(bak_path, config_path)
        if isinstance(error, NotRestartedError):  # le tunnel tourne toujours avec l'ancienne
            raise RuntimeError(f"{error}. Previous config restored.")
        try:
            _restart_cloudflared()
        except RuntimeError as again:
            raise RuntimeError(
                f"{error}. Previous config restored, but cloudflared still fails: {again}"
            )
        raise RuntimeError(f"{error}. Previous config restored.")
    gitsync.schedule(message, _read_raw())


# ---------------------------------------------------------------------------
# Helpers sur les règles ingress
# ---------------------------------------------------------------------------

def _get_rules(data: dict) -> list:
    return data.get("ingress", [])


def _catchall_rule() -> dict:
    return {"service": "http_status:404"}


def _covers(rule: dict, hostname: str) -> bool:
    """Vrai si `rule` capte tout le trafic de `hostname` (joker ou catch-all)."""
    if rule.get("path"):
        return False  # ne capte qu'une partie des URL
    pattern = rule.get("hostname") or "*"
    if pattern == "*":
        return True
    return (
        pattern.startswith("*.")
        and pattern != hostname
        and hostname.endswith(pattern[1:])
    )


def _insert_rule(rules: list, rule: dict):
    """
    cloudflared applique la première règle qui correspond : la nouvelle règle
    passe donc juste avant la première qui la masquerait. L'ordre des règles
    existantes ne change pas.
    """
    for i, existing in enumerate(rules):
        if _covers(existing, rule["hostname"]):
            rules.insert(i, rule)
            return
    rules.append(rule)


def _ensure_catchall(rules: list):
    last = rules[-1] if rules else None
    if last is None or last.get("path") or (last.get("hostname") or "*") != "*":
        rules.append(_catchall_rule())


def _find_rule_index(rules: list, hostname: str, path: str | None = None) -> int | None:
    """`path` précise laquelle choisir si plusieurs règles ont la même adresse ("" : sans chemin)."""
    for i, rule in enumerate(rules):
        if rule.get("hostname") == hostname and path in (None, rule.get("path") or ""):
            return i
    return None


def _clean_rule(payload: dict) -> dict:
    """Supprime les clés None récursivement."""
    result = {}
    for k, v in payload.items():
        if v is None:
            continue
        if isinstance(v, dict):
            cleaned = _clean_rule(v)
            if cleaned:
                result[k] = cleaned
        else:
            result[k] = v
    return result


# ---------------------------------------------------------------------------
# Opérations publiques
# ---------------------------------------------------------------------------

def list_ingress() -> dict:
    return _read_config()


def send_to_git():
    """Envoie la config en place, y compris si elle a été modifiée à la main."""
    with _lock:  # jamais pendant une modification pas encore validée
        gitsync.schedule("Envoi manuel", _read_raw())


def check_config() -> tuple[bool, str]:
    """Valide le config.yml en place, sans rien modifier."""
    return _run_validation(CONFIG_YML)


def get_ingress(hostname: str) -> dict:
    data = _read_config()
    rules = _get_rules(data)
    idx = _find_rule_index(rules, hostname)
    if idx is None:
        return None
    return rules[idx]


def add_ingress(payload: dict, force: bool = False) -> dict:
    hostname = payload.get("hostname")
    if not hostname:
        raise ValueError("hostname is required")

    with _lock:
        data = _read_config()
        rules = _get_rules(data)

        if _find_rule_index(rules, hostname) is not None:
            raise ValueError(f"Rule for '{hostname}' already exists. Use PUT to update.")

        new_rule = _clean_rule(payload)
        _insert_rule(rules, new_rule)
        _ensure_catchall(rules)

        data["ingress"] = rules
        _apply_config(data, f"Ajout de {hostname}",
                      None if force else str(new_rule.get("service", "")))
        return new_rule


def update_ingress(hostname: str, payload: dict, force: bool = False) -> dict:
    with _lock:
        data = _read_config()
        rules = _get_rules(data)
        idx = _find_rule_index(rules, hostname)
        if idx is None:
            raise ValueError(f"Rule for '{hostname}' not found.")

        payload["hostname"] = hostname
        new_rule = _clean_rule(payload)
        rules[idx] = new_rule

        data["ingress"] = rules
        _apply_config(data, f"Modification de {hostname}",
                      None if force else str(new_rule.get("service", "")))
        return new_rule


def delete_ingress(hostname: str, path: str | None = None) -> dict:
    with _lock:
        data = _read_config()
        rules = _get_rules(data)
        idx = _find_rule_index(rules, hostname, path)
        if idx is None:
            raise ValueError(f"Rule for '{hostname}' not found.")

        removed = rules.pop(idx)
        _ensure_catchall(rules)

        data["ingress"] = rules
        _apply_config(data, f"Suppression de {hostname}")
        return removed
