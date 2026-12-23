import os
from dotenv import load_dotenv

ENV_FILE           = os.getenv("ENV_FILE",    "/etc/cloudflare-manager/.env")
load_dotenv(ENV_FILE)

CONFIG_YML         = os.getenv("CONFIG_YML",  "/etc/cloudflared/config.yml")
KEYS_FILE          = os.getenv("KEYS_FILE",   "/etc/cloudflare-manager/keys.json")
BAK_DIR            = os.getenv("BAK_DIR",     "/etc/cloudflare-manager/backups")
BAK_RETENTION_DAYS = int(os.getenv("BAK_RETENTION_DAYS", "30"))
API_PORT           = int(os.getenv("API_PORT", "8000"))
CLOUDFLARED_SVC    = os.getenv("CLOUDFLARED_SVC", "cloudflared")
CLOUDFLARED_BIN    = os.getenv("CLOUDFLARED_BIN", "cloudflared")
GIT_KEY_FILE       = os.getenv("GIT_KEY_FILE", "/etc/cloudflare-manager/git_key")
GIT_SYNC_DIR       = os.getenv("GIT_SYNC_DIR", "/etc/cloudflare-manager/git")
