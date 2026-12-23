"""Page web : consultation de config.yml et ajout manuel d'une règle."""
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Literal

from dotenv import dotenv_values, set_key
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import gitsync
import totp
from admin import describe_keys, generate_key, remove_key
from auth import came_through_tunnel
from config import CONFIG_YML, ENV_FILE
from ingress import (
    InvalidRuleError, UnreachableTargetError, add_ingress, check_config, service_state,
    delete_ingress, list_ingress, send_to_git,
)

router = APIRouter(prefix="/ui", tags=["ui"], include_in_schema=False)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
COOKIE = "cfm_session"
SESSION_TTL = 8 * 3600
MAX_FAILURES = 5
LOCKOUT = 60

_lock = threading.Lock()
_sessions: dict[str, float] = {}               # jeton -> expiration
_failures: dict[str, tuple[int, float]] = {}   # ip -> (échecs, date du dernier)


# ---------------------------------------------------------------------------
# Identifiants — stockés dans .env, le mot de passe uniquement sous forme de hash
# ---------------------------------------------------------------------------

def _scrypt(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}:{_scrypt(password, salt)}"


def _credentials() -> tuple[str, str] | None:
    """Relit .env à chaque fois : retirer les lignes suffit à réinitialiser l'accès."""
    values = dotenv_values(ENV_FILE)
    user, hashed = values.get("UI_USER"), values.get("UI_PASSWORD_HASH")
    return (user, hashed) if user and hashed else None


def _verify(credentials: tuple[str, str], username: str, password: str) -> bool:
    user, hashed = credentials
    salt, _, digest = hashed.partition(":")
    try:
        computed = _scrypt(password, bytes.fromhex(salt))
    except ValueError:
        return False
    same_password = hmac.compare_digest(computed, digest)
    return hmac.compare_digest(user.encode(), username.encode()) and same_password


# ---------------------------------------------------------------------------
# Sessions — en mémoire : un redémarrage du service déconnecte
# ---------------------------------------------------------------------------

def _open_session(request: Request, response: Response):
    now = time.time()
    for token in [t for t, expires in list(_sessions.items()) if expires < now]:
        _sessions.pop(token, None)
    token = secrets.token_urlsafe(32)
    _sessions[token] = now + SESSION_TTL
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, path="/ui",
                        httponly=True, samesite="strict", secure=https)


def _is_authenticated(request: Request) -> bool:
    return _sessions.get(request.cookies.get(COOKIE, ""), 0) > time.time()


def require_session(request: Request):
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Connexion requise")


def require_page(request: Request):
    """Un autre site ne peut pas envoyer cet en-tête : bloque les requêtes forgées."""
    if request.headers.get("x-requested-with") != "cloudflare-manager":
        raise HTTPException(status_code=403, detail="Requête refusée")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class Setup(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.@-]{1,64}$")
    password: str = Field(min_length=10, max_length=256)


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class Rule(BaseModel):
    hostname: str = Field(min_length=1)
    service: str = Field(min_length=1)
    path: str | None = None
    no_tls_verify: bool = False
    force: bool = False


class GitRepo(BaseModel):
    repo: str = Field(min_length=1, max_length=300)


class TotpConfirm(BaseModel):
    code: str = Field(max_length=20)


class ApiKey(BaseModel):
    label: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    duration: Literal["3m", "6m", "1y", "infinite"]
    rights: list[Literal["read", "add", "update", "delete"]] = Field(min_length=1)


@router.get("")
def page():
    return FileResponse(os.path.join(STATIC_DIR, "ui.html"), headers={
        "Content-Security-Policy":
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "Cache-Control": "no-cache",
    })


@router.get("/api/state")
def state(request: Request):
    return {"configured": _credentials() is not None,
            "authenticated": _is_authenticated(request)}


@router.post("/api/setup", dependencies=[Depends(require_page)])
def setup(body: Setup, request: Request, response: Response):
    """Première connexion : crée l'unique compte."""
    if came_through_tunnel(request):
        raise HTTPException(
            status_code=403,
            detail="La première connexion doit se faire depuis le réseau local")
    with _lock:
        if _credentials():
            raise HTTPException(status_code=409, detail="Le compte existe déjà")
        set_key(ENV_FILE, "UI_PASSWORD_HASH", _hash_password(body.password))
        set_key(ENV_FILE, "UI_USER", body.username)
    _open_session(request, response)
    return {"authenticated": True}


@router.post("/api/login", dependencies=[Depends(require_page)])
def login(body: Login, request: Request, response: Response):
    ip = request.client.host
    with _lock:
        count, last = _failures.get(ip, (0, 0.0))
        if time.time() - last > LOCKOUT:
            count = 0
        if count >= MAX_FAILURES:
            raise HTTPException(status_code=429,
                                detail="Trop d'essais, réessaie dans une minute")
        credentials = _credentials()
        if not credentials or not _verify(credentials, body.username, body.password):
            _failures[ip] = (count + 1, time.time())
            raise HTTPException(status_code=401, detail="Identifiants incorrects")
        _failures.pop(ip, None)
    _open_session(request, response)
    return {"authenticated": True}


@router.post("/api/logout", dependencies=[Depends(require_page)])
def logout(request: Request, response: Response):
    _sessions.pop(request.cookies.get(COOKIE, ""), None)
    response.delete_cookie(COOKIE, path="/ui")
    return {"authenticated": False}


@router.get("/api/config", dependencies=[Depends(require_session)])
def read_config():
    with open(CONFIG_YML, "r") as f:
        raw = f.read()
    return {"raw": raw, "rules": list_ingress().get("ingress", [])}


@router.post("/api/check",
             dependencies=[Depends(require_page), Depends(require_session)])
def check():
    try:
        valid, output = check_config()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"valid": valid, "output": output}


@router.post("/api/rules", status_code=201,
             dependencies=[Depends(require_page), Depends(require_session)])
def add_rule(body: Rule):
    payload = {
        "hostname": body.hostname.strip(),
        "service": body.service.strip(),
        "path": (body.path or "").strip() or None,
        "originRequest": {"noTLSVerify": True} if body.no_tls_verify else None,
    }
    try:
        return add_ingress(payload, body.force)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except UnreachableTargetError:
        raise HTTPException(
            status_code=422,
            detail=f"La cible {payload['service']} ne répond pas. Corrige l'adresse, ou coche "
                   "« Enregistrer même si la cible ne répond pas ».")
    except InvalidRuleError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/rules/{hostname}",
               dependencies=[Depends(require_page), Depends(require_session)])
def delete_rule(hostname: str, path: str = ""):
    try:
        return delete_ingress(hostname, path)
    except ValueError:
        raise HTTPException(status_code=404, detail="Cette règle n'existe plus, actualise la page")
    except InvalidRuleError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/keys", dependencies=[Depends(require_session)])
def list_keys():
    return describe_keys()


@router.post("/api/keys", status_code=201,
             dependencies=[Depends(require_page), Depends(require_session)])
def create_key(body: ApiKey):
    try:
        return generate_key(body.label, body.duration, body.rights)
    except HTTPException as e:
        if e.status_code == 409:
            e.detail = f"Le nom « {body.label} » est déjà utilisé"
        raise


@router.delete("/api/keys/{label:path}",
               dependencies=[Depends(require_page), Depends(require_session)])
def delete_key(label: str):
    remove_key(label)
    return {"deleted": label}


@router.get("/api/git", dependencies=[Depends(require_session)])
def git_status():
    return gitsync.status()


@router.post("/api/git", dependencies=[Depends(require_page), Depends(require_session)])
def git_configure(body: GitRepo):
    try:
        gitsync.configure(body.repo)
    except gitsync.GitSyncError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return gitsync.status()


@router.post("/api/git/push", dependencies=[Depends(require_page), Depends(require_session)])
def git_push():
    send_to_git()
    return gitsync.status()


@router.get("/api/totp", dependencies=[Depends(require_session)])
def totp_status():
    return {"configured": totp.is_configured()}


@router.post("/api/totp/setup", dependencies=[Depends(require_page), Depends(require_session)])
def totp_setup(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return totp.start_setup(_credentials()[0])


@router.post("/api/totp/confirm", dependencies=[Depends(require_page), Depends(require_session)])
def totp_confirm(body: TotpConfirm):
    try:
        totp.confirm_setup(body.code.replace(" ", ""))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"configured": True}


@router.get("/api/service", dependencies=[Depends(require_session)])
def tunnel_service():
    return {"state": service_state()}
