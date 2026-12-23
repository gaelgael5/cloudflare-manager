import calendar
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request
from auth import RIGHTS, came_through_tunnel, is_expired, key_rights
from config import KEYS_FILE

router = APIRouter(prefix="/admin", tags=["admin"])


# Durées proposées, en mois (None : sans expiration)
DURATIONS = {"3m": 3, "6m": 6, "1y": 12, "infinite": None}

_lock = threading.Lock()


def _require_localhost(request: Request):
    if came_through_tunnel(request):
        raise HTTPException(status_code=403, detail="Admin endpoints are localhost only")
    if os.getenv("TESTING") == "1":
        return
    client_ip = request.client.host
    if client_ip not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="Admin endpoints are localhost only")


def _load_keys() -> list[dict]:
    if not os.path.exists(KEYS_FILE):
        return []
    with open(KEYS_FILE, "r") as f:
        return json.load(f)


def _save_keys(keys: list[dict]):
    os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)
    with open(KEYS_FILE, "w") as f:
        json.dump(keys, f, indent=2)


def _add_months(date: datetime, months: int) -> datetime:
    years, month = divmod(date.month - 1 + months, 12)
    year, month = date.year + years, month + 1
    day = min(date.day, calendar.monthrange(year, month)[1])  # 30 nov. + 3 mois -> 28 fév.
    return date.replace(year=year, month=month, day=day)


def describe_keys() -> list[dict]:
    """Ne retourne jamais la valeur des clés."""
    return [{"label": k["label"], "active": k["active"],
             "expires_at": k.get("expires_at"), "expired": is_expired(k),
             "rights": key_rights(k)}
            for k in _load_keys()]


def generate_key(label: str, duration: str = "infinite",
                 rights: list[str] | None = None) -> dict:
    """
    Crée une clé (GUID). Seule occasion où sa valeur est retournée en clair.
    rights=None : tous les droits.
    """
    label = label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="label is required")
    if duration not in DURATIONS:
        raise HTTPException(status_code=400,
                            detail=f"duration must be one of: {', '.join(DURATIONS)}")
    if rights is None:
        rights = list(RIGHTS)
    if not isinstance(rights, list) or not rights or any(r not in RIGHTS for r in rights):
        raise HTTPException(status_code=400,
                            detail=f"rights must be a non-empty list among: {', '.join(RIGHTS)}")
    months = DURATIONS[duration]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    entry = {
        "key": str(uuid.uuid4()),
        "label": label,
        "active": True,
        "expires_at": _add_months(now, months).isoformat() if months else None,
        "rights": [r for r in RIGHTS if r in rights],
    }
    with _lock:
        keys = _load_keys()
        if any(k["label"] == label for k in keys):
            raise HTTPException(status_code=409, detail=f"Label '{label}' already exists")
        keys.append(entry)
        _save_keys(keys)
    return entry


def remove_key(label: str):
    with _lock:
        keys = _load_keys()
        updated = [k for k in keys if k["label"] != label]
        if len(updated) == len(keys):
            raise HTTPException(status_code=404, detail=f"Label '{label}' not found")
        _save_keys(updated)


@router.get("/keys")
def list_keys(request: Request):
    _require_localhost(request)
    return describe_keys()


@router.post("/keys")
def create_key(request: Request, body: dict):
    _require_localhost(request)
    return generate_key(str(body.get("label", "")), str(body.get("duration", "infinite")),
                        body.get("rights"))


@router.delete("/keys/{label}")
def delete_key(label: str, request: Request):
    _require_localhost(request)
    remove_key(label)
    return {"deleted": label}


@router.patch("/keys/{label}/deactivate")
def deactivate_key(label: str, request: Request):
    _require_localhost(request)
    keys = _load_keys()
    for k in keys:
        if k["label"] == label:
            k["active"] = False
            _save_keys(keys)
            return {"label": label, "active": False}
    raise HTTPException(status_code=404, detail=f"Label '{label}' not found")


@router.patch("/keys/{label}/activate")
def activate_key(label: str, request: Request):
    _require_localhost(request)
    keys = _load_keys()
    for k in keys:
        if k["label"] == label:
            k["active"] = True
            _save_keys(keys)
            return {"label": label, "active": True}
    raise HTTPException(status_code=404, detail=f"Label '{label}' not found")
