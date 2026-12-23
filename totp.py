"""
Accès éphémère pour un agent : un code TOTP (RFC 6238, 6 chiffres, 30 s) donné
par l'utilisateur est échangé contre un jeton temporaire.

Ni les codes, ni les jetons, ni le secret ne sont journalisés.
"""
import base64
import hashlib
import hmac
import secrets
import struct
import threading
import time
from urllib.parse import quote, urlencode

import segno
from dotenv import dotenv_values, set_key
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from config import ENV_FILE

ISSUER = "Cloudflare Manager"
STEP = 30
# Le code passe par une conversation avant d'arriver ici : on accepte aussi
# les deux codes précédents (60 à 90 s de validité).
STEPS_BEFORE = 2
STEPS_AFTER = 1
TOKEN_TTL = 600
SETUP_TTL = 600
MAX_FAILURES = 5
LOCKOUT = 900

router = APIRouter(prefix="/auth", tags=["auth"])

_lock = threading.Lock()
_tokens: dict[str, float] = {}                # jeton -> expiration
_last_step = -1                               # dernier pas utilisé (anti-rejeu)
_failures: tuple[int, float] = (0, 0.0)       # échecs, date du dernier
_setup: tuple[str, float] | None = None       # secret pas encore confirmé, expiration


def _code(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def _matching_step(secret: str, code: str) -> int | None:
    now = int(time.time()) // STEP
    for step in range(now + STEPS_AFTER, now - STEPS_BEFORE - 1, -1):
        if hmac.compare_digest(_code(secret, step).encode(), code.encode()):
            return step
    return None


def _secret() -> str | None:
    return dotenv_values(ENV_FILE).get("TOTP_SECRET") or None


def is_configured() -> bool:
    return _secret() is not None


# ---------------------------------------------------------------------------
# Initialisation, depuis la page web
# ---------------------------------------------------------------------------

def start_setup(account: str) -> dict:
    """Prépare un nouveau secret. L'ancien reste valable tant que rien n'est confirmé."""
    global _setup
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    with _lock:
        _setup = (secret, time.time() + SETUP_TTL)
    label = f"{quote(ISSUER)}:{quote(account)}"
    uri = f"otpauth://totp/{label}?" + urlencode(
        {"secret": secret, "issuer": ISSUER, "algorithm": "SHA1", "digits": 6, "period": STEP},
        quote_via=quote)
    qr = segno.make_qr(uri).svg_data_uri(scale=5, dark="#000", light="#fff")
    return {"secret": secret, "qr": qr}


def confirm_setup(code: str):
    """Enregistre le nouveau secret si l'application affiche le bon code."""
    global _setup, _last_step, _failures
    with _lock:
        if not _setup or _setup[1] < time.time():
            raise ValueError("L'initialisation a expiré, recommence")
        step = _matching_step(_setup[0], code)
        if step is None:
            raise ValueError("Code incorrect. Vérifie aussi l'heure de la machine.")
        set_key(ENV_FILE, "TOTP_SECRET", _setup[0])
        _setup = None
        _last_step = step
        _failures = (0, 0.0)
        _tokens.clear()


# ---------------------------------------------------------------------------
# Échange code -> jeton
# ---------------------------------------------------------------------------

def is_valid_token(token: str) -> bool:
    return _tokens.get(token, 0) > time.time()


class TotpCode(BaseModel):
    code: str = Field(description="Code à 6 chiffres donné par l'utilisateur", examples=["123456"])


@router.post("/totp")
def exchange_code(body: TotpCode):
    """
    Échange un code TOTP contre un jeton valable 10 minutes sur /ingress.
    Un code ne sert qu'une fois. Le jeton s'utilise dans `Authorization: Bearer <token>`.
    """
    global _last_step, _failures
    code = body.code.replace(" ", "")
    now = time.time()
    with _lock:
        count, last = _failures
        if now - last > LOCKOUT:
            count = 0
        if count >= MAX_FAILURES:
            wait = int(last + LOCKOUT - now) + 1
            raise HTTPException(status_code=429, headers={"Retry-After": str(wait)},
                                detail=f"Too many invalid codes, retry in {wait}s")
        secret = _secret()
        if not secret:
            raise HTTPException(status_code=401, detail="TOTP is not configured")
        step = _matching_step(secret, code)
        if step is None:
            _failures = (count + 1, now)
            raise HTTPException(status_code=401,
                                detail="Invalid or expired code. Ask the user for a new one.")
        if step <= _last_step:
            raise HTTPException(status_code=401,
                                detail="Code already used. Ask the user for the next one.")
        _last_step = step
        _failures = (0, 0.0)
        for token in [t for t, expires in _tokens.items() if expires < now]:
            del _tokens[token]
        token = secrets.token_urlsafe(32)
        _tokens[token] = now + TOKEN_TTL
    return {"token": token, "token_type": "Bearer", "expires_in": TOKEN_TTL}
