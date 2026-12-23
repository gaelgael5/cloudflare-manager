import json
import os
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from config import KEYS_FILE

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


def verify_api_key(credentials: HTTPAuthorizationCredentials | None = Security(security)):
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    keys = _load_keys()
    for entry in keys:
        if entry.get("active", False) and entry.get("key") == token:
            return entry["label"]
    raise HTTPException(status_code=401, detail="Invalid or inactive API key")
