import json
import os
from datetime import datetime, timezone
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import totp
from config import KEYS_FILE

# Droits d'une clé, un par action sur /ingress
RIGHTS = ("read", "add", "update", "delete")

# auto_error=False : sans clé, HTTPBearer répondrait 403 au lieu de 401
security = HTTPBearer(auto_error=False)


def came_through_tunnel(request: Request) -> bool:
    """
    cloudflared tourne sur cette machine : une requête venue d'Internet arrive
    donc depuis 127.0.0.1. Cloudflare y ajoute toujours ces en-têtes.
    """
    return "cf-ray" in request.headers or "cf-connecting-ip" in request.headers


def _load_keys() -> list[dict]:
    if not os.path.exists(KEYS_FILE):
        return []
    with open(KEYS_FILE, "r") as f:
        return json.load(f)


def is_expired(entry: dict) -> bool:
    """Une clé sans date d'expiration est valable indéfiniment."""
    expires_at = entry.get("expires_at")
    return bool(expires_at) and datetime.fromisoformat(expires_at) <= datetime.now(timezone.utc)


def key_rights(entry: dict) -> list[str]:
    """Une clé créée avant l'ajout des droits garde tous les accès."""
    return entry.get("rights", list(RIGHTS))


def _check_access(credentials: HTTPAuthorizationCredentials | None, right: str) -> str:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    if totp.is_valid_token(token):
        return "totp"
    keys = _load_keys()
    for entry in keys:
        if entry.get("active", False) and entry.get("key") == token:
            if is_expired(entry):
                raise HTTPException(status_code=401, detail="Expired API key")
            if right not in key_rights(entry):
                raise HTTPException(status_code=403,
                                    detail=f"This API key does not have the '{right}' right")
            return entry["label"]
    raise HTTPException(status_code=401, detail="Invalid or inactive API key")


def require_right(right: str):
    """Dépendance : clé d'API ayant ce droit, ou jeton TOTP (qui a tous les droits)."""
    def check(credentials: HTTPAuthorizationCredentials | None = Security(security)) -> str:
        return _check_access(credentials, right)
    return check
