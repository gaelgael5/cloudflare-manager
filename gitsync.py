"""
Copie de config.yml dans un dépôt Git, après chaque modification réussie.

L'envoi se fait en arrière-plan : une panne de GitHub ne retarde ni n'annule
jamais une modification du tunnel.
"""
import json
import os
import re
import shlex
import subprocess
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from dotenv import dotenv_values, set_key

from config import ENV_FILE, GIT_KEY_FILE, GIT_SYNC_DIR

BRANCH = "main"
FILENAME = "config.yml"
TIMEOUT = 60

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gitsync")  # un envoi à la fois
_lock = threading.Lock()
_pending = 0
_error: str | None = None


class GitSyncError(Exception):
    """Message destiné à l'utilisateur."""


# ---------------------------------------------------------------------------
# Réglages
# ---------------------------------------------------------------------------

def _repo() -> str | None:
    return dotenv_values(ENV_FILE).get("GIT_REPO") or None


def _normalize(address: str) -> str:
    """Accepte l'adresse SSH ou celle copiée depuis le navigateur."""
    address = address.strip()
    web = re.fullmatch(r"https://([A-Za-z0-9.-]+)/([\w.-]+/[\w.-]+?)(?:\.git)?/?", address)
    if web:
        return f"git@{web[1]}:{web[2]}.git"
    if re.fullmatch(r"git@[A-Za-z0-9][A-Za-z0-9.-]*:[\w.-]+(/[\w.-]+)+", address):
        return address
    raise GitSyncError("Adresse non reconnue. Exemple : https://github.com/nom/cloudflare-config")


def _github_name(repo: str) -> str | None:
    match = re.fullmatch(r"git@github\.com:([\w.-]+/[\w.-]+?)(?:\.git)?", repo)
    return match[1] if match else None


def _refuse_public(repo: str):
    """config.yml montre les adresses internes : il ne doit pas aller dans un dépôt public."""
    name = _github_name(repo)
    if not name:
        return
    request = urllib.request.Request(f"https://api.github.com/repos/{name}",
                                     headers={"User-Agent": "cloudflare-manager"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            public = json.load(response).get("private") is False
    except (urllib.error.URLError, OSError, ValueError):
        return  # 404 : dépôt privé, invisible sans identification
    if public:
        raise GitSyncError("Ce dépôt est public : tes adresses internes seraient visibles "
                           "de tous. Rends-le privé, puis recommence.")


def _public_key() -> str | None:
    try:
        with open(GIT_KEY_FILE + ".pub") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def configure(address: str):
    """Enregistre le dépôt et crée la clé de déploiement si besoin."""
    global _error
    repo = _normalize(address)
    _refuse_public(repo)
    with _lock:
        if not _public_key():
            try:
                result = subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "cloudflare-manager",
                     "-f", GIT_KEY_FILE],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL)
            except FileNotFoundError:
                raise GitSyncError("ssh-keygen est absent : installe le paquet openssh-client")
            if result.returncode != 0:
                raise GitSyncError(f"Création de la clé impossible : {result.stderr.strip()}")
        set_key(ENV_FILE, "GIT_REPO", repo)
        _error = None


def status() -> dict:
    repo = _repo()
    name = _github_name(repo) if repo else None
    last = None
    if repo and os.path.isdir(os.path.join(GIT_SYNC_DIR, ".git")):
        result = _run("log", "-1", "--format=%cI%x09%s", f"origin/{BRANCH}", check=False)
        if result.returncode == 0:
            date, _, message = result.stdout.strip().partition("\t")
            last = {"date": date, "message": message}
    return {
        "repo": repo,
        "public_key": _public_key() if repo else None,
        "keys_url": f"https://github.com/{name}/settings/keys/new" if name else None,
        "pending": _pending > 0,
        "error": _error,
        "last": last,
    }


# ---------------------------------------------------------------------------
# Envoi
# ---------------------------------------------------------------------------

def _explain(output: str) -> str:
    if "Permission denied" in output or "Repository not found" in output:
        return "GitHub refuse l'accès : la clé n'est pas ajoutée au dépôt, ou l'adresse est fausse."
    if "read only" in output or "read-only" in output:
        return "La clé est en lecture seule : recrée-la sur GitHub en cochant « Allow write access »."
    return f"Envoi impossible : {output.strip() or 'erreur inconnue'}"


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    ssh = ["ssh", "-i", GIT_KEY_FILE, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
           "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={GIT_KEY_FILE}.known_hosts"]
    env = {**os.environ, "GIT_SSH_COMMAND": shlex.join(ssh), "GIT_TERMINAL_PROMPT": "0",
           "LC_ALL": "C"}
    try:
        result = subprocess.run(
            ["git", "-C", GIT_SYNC_DIR, "-c", "user.name=cloudflare-manager",
             "-c", "user.email=cloudflare-manager@localhost", "-c", "commit.gpgsign=false", *args],
            capture_output=True, text=True, env=env, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise GitSyncError("Le dépôt Git ne répond pas.")
    if check and result.returncode != 0:
        raise GitSyncError(_explain(result.stderr))
    return result


def _push(repo: str, message: str, content: str):
    os.makedirs(GIT_SYNC_DIR, mode=0o750, exist_ok=True)
    if not os.path.isdir(os.path.join(GIT_SYNC_DIR, ".git")):
        _run("init", "-q", "-b", BRANCH)
        _run("remote", "add", "origin", repo)
    _run("remote", "set-url", "origin", repo)

    unreachable = None
    try:
        _run("fetch", "-q", "--prune", "origin")
    except GitSyncError as e:
        unreachable = e
    else:
        remote = f"origin/{BRANCH}"
        if _run("rev-parse", "-q", "--verify", remote, check=False).returncode == 0:
            # Repart du dépôt distant, sauf s'il ne manque que nos envois en attente.
            ahead = _run("merge-base", "--is-ancestor", remote, "HEAD", check=False)
            if ahead.returncode != 0:
                _run("checkout", "-q", "-f", "-B", BRANCH, remote)

    with open(os.path.join(GIT_SYNC_DIR, FILENAME), "w") as f:
        f.write(content)
    _run("add", "--", FILENAME)
    if _run("diff", "--cached", "--quiet", check=False).returncode != 0:
        _run("commit", "-q", "-m", message)
    # Hors ligne : le commit reste ici et partira avec l'envoi suivant.
    if unreachable:
        raise unreachable
    _run("push", "-q", "origin", BRANCH)


def _job(repo: str, message: str, content: str):
    global _pending, _error
    error = None
    try:
        _push(repo, message, content)
    except GitSyncError as e:
        error = str(e)
    except Exception as e:
        error = f"Envoi impossible : {e}"
    if error:
        print(f"gitsync: {error}", flush=True)
    with _lock:
        _error = error
        _pending -= 1


def schedule(message: str, content: str):
    """Programme l'envoi de `content`. Sans dépôt configuré, ne fait rien."""
    global _pending
    repo = _repo()
    if not repo:
        return
    with _lock:
        _pending += 1
    _worker.submit(_job, repo, message, content)
