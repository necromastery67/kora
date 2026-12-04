# language: Python, file: kora/config.py
# reads .env, then data/settings.json on top of it; exposes settings
import ipaddress
import json
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

PROVIDER_TYPES = ("anthropic", "openai")
# used when neither .env nor the settings window names an address
DEFAULT_BASE_URL = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
}
# USD per 1M tokens for the models the default settings were tested with.
# Other models are priced from the settings window or counted as unknown.
KNOWN_PRICES = {
    "anthropic/claude-haiku-5.5": {"in": 0.10, "out": 0.50},
    "anthropic/claude-sonnet-5.5": {"in": 2.00, "out": 10.00},
}


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


# --- LLM provider. .env is the fallback; data/settings.json (the settings window) wins ---
LLM_TYPE = (_env("LLM_TYPE") or "anthropic").lower()
LLM_API_KEY = _env("LLM_API_KEY") or _env("OFOX_API_KEY")
LLM_BASE_URL = (_env("LLM_BASE_URL") or _env("OFOX_BASE_URL")).rstrip("/")
MODEL_DEFAULT = _env("MODEL_DEFAULT")
MODEL_ESCALATE = _env("MODEL_ESCALATE")
_CUSTOM_PRICES = {}     # model -> {"in": x, "out": y}, from the settings window

MAX_TOKENS = int(os.getenv("MAX_TOKENS", "4096"))
CONTEXT_LIMIT = int(os.getenv("CONTEXT_LIMIT", "1000000"))
COMPANY_NAME = _env("COMPANY_NAME")

CACHE_TTL = _env("CACHE_TTL", "5m")          # "5m" | "1h"
STREAM_DEFAULT = _env("STREAM_DEFAULT", "true").lower() == "true"

DOCS_DIR = ROOT / "docs"
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "kora.db"
STATIC_DIR = ROOT / "static"

DATA_DIR.mkdir(exist_ok=True)
DOCS_DIR.mkdir(exist_ok=True)

SETTINGS_PATH = DATA_DIR / "settings.json"
SECRET_PATH = DATA_DIR / "session_secret"
_SESSION_SECRET = None

# the host the stored key was issued for; the key is never sent to another host
_KEY_HOST = ""


def session_secret() -> bytes:
    """HMAC key for the login cookie. From env, else a file created once."""
    global _SESSION_SECRET
    if _SESSION_SECRET:
        return _SESSION_SECRET
    env = os.getenv("KORA_SESSION_SECRET", "").strip()
    if env:
        _SESSION_SECRET = env.encode()
        return _SESSION_SECRET
    if SECRET_PATH.exists():
        raw = SECRET_PATH.read_text(encoding="utf-8").strip()
        if raw:
            _SESSION_SECRET = raw.encode()
            return _SESSION_SECRET
    raw = secrets.token_hex(32)
    SECRET_PATH.write_text(raw, encoding="utf-8")
    _SESSION_SECRET = raw.encode()
    return _SESSION_SECRET


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_local(url: str) -> bool:
    """True for this machine and the local network: Ollama and friends need no key."""
    h = host_of(url)
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_private
    except ValueError:
        return False


def base_url() -> str:
    return LLM_BASE_URL or DEFAULT_BASE_URL.get(LLM_TYPE, "")


def demo_mode() -> bool:
    """True when there is nothing to talk to: no key and not a local runtime."""
    return not (LLM_API_KEY or is_local(base_url()))


def models() -> list[str]:
    return [m for m in dict.fromkeys(m for m in (MODEL_DEFAULT, MODEL_ESCALATE) if m)]


def price_for(model: str):
    return _CUSTOM_PRICES.get(model) or KNOWN_PRICES.get(model)


def _number(v, field: str) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"цена «{field}» должна быть числом")
    if not 0 <= n <= 1_000_000:
        raise ValueError(f"цена «{field}» должна быть числом от 0 до 1000000")
    return n


def _prices(p: dict, model: str, escalate: str) -> dict:
    """Custom prices keyed by model; a price needs both numbers."""
    src = p.get("prices") or {}
    out = {}
    for prefix, name in (("", model), ("escalate_", escalate)):
        vin, vout = src.get(prefix + "in"), src.get(prefix + "out")
        if vin in (None, "") and vout in (None, ""):
            continue
        if not name:
            raise ValueError("цену можно указать только для заданной модели")
        if name in out:
            raise ValueError("цену можно указать только один раз для каждой модели")
        out[name] = {"in": _number(vin, "вход"), "out": _number(vout, "выход")}
    return out


def _target(p: dict) -> tuple:
    """Validated (type, base_url, model, model_escalate); missing fields fall back to the active ones."""
    ptype = str(p.get("type") or LLM_TYPE).lower()
    if ptype not in PROVIDER_TYPES:
        raise ValueError("неизвестный тип провайдера")
    url = str(p.get("base_url") if p.get("base_url") is not None else LLM_BASE_URL).strip().rstrip("/")
    if url and not url.lower().startswith(("http://", "https://")):
        raise ValueError("адрес API должен начинаться с http:// или https://")
    names = []
    for key in ("model", "model_escalate"):
        v = str(p.get(key) or "").strip()
        if len(v) > 200:
            raise ValueError("слишком длинное имя модели")
        names.append(v)
    return ptype, url, names[0], names[1]


def apply_provider(p: dict, save: bool = True):
    """Make p the active provider. An empty api_key keeps the stored key, unless the API host changes."""
    global LLM_TYPE, LLM_API_KEY, LLM_BASE_URL, MODEL_DEFAULT, MODEL_ESCALATE, _KEY_HOST, _CUSTOM_PRICES
    ptype, url, model, escalate = _target(p)
    key = str(p.get("api_key") or "").strip()
    if len(key) > 4096:
        raise ValueError("слишком длинный API-ключ")
    prices = _prices(p, model, escalate)
    host = host_of(url or DEFAULT_BASE_URL[ptype])
    if key:
        new_key, new_host = key, host
    elif host != _KEY_HOST:
        # the stored key belongs to another host: never send it there
        new_key, new_host = "", ""
    else:
        new_key, new_host = LLM_API_KEY, _KEY_HOST
    LLM_TYPE, LLM_BASE_URL, MODEL_DEFAULT, MODEL_ESCALATE = ptype, url, model, escalate
    LLM_API_KEY, _KEY_HOST, _CUSTOM_PRICES = new_key, new_host, prices
    if save:
        save_settings()


def probe_target(p: dict) -> dict:
    """What a connection test may use: unsaved provider fields plus the stored key of the same host."""
    ptype, url, model, _ = _target(p)
    if not model:
        raise ValueError("укажите имя модели")
    url = url or DEFAULT_BASE_URL[ptype]
    key = str(p.get("api_key") or "").strip()
    if not key and host_of(url) == _KEY_HOST:
        key = LLM_API_KEY
    return {"type": ptype, "base_url": url, "api_key": key, "model": model}


def provider_public() -> dict:
    """Provider fields for the settings window. The key itself never leaves the server."""
    return {
        "type": LLM_TYPE,
        "base_url": base_url(),
        "model": MODEL_DEFAULT,
        "model_escalate": MODEL_ESCALATE,
        "has_key": bool(LLM_API_KEY),
        # the last four characters are a hint for the user; a key that short is shown not at all
        "key_hint": LLM_API_KEY[-4:] if len(LLM_API_KEY) >= 8 else "",
        "demo_mode": demo_mode(),
        "prices": _prices_of(price_for),
    }


def _prices_of(lookup) -> dict:
    out = {}
    for prefix, model in (("", MODEL_DEFAULT), ("escalate_", MODEL_ESCALATE)):
        p = lookup(model) if model else None
        if p:
            out[prefix + "in"], out[prefix + "out"] = p["in"], p["out"]
    return out


def save_settings():
    SETTINGS_PATH.write_text(
        json.dumps({
            "cache_ttl": CACHE_TTL,
            "stream_default": STREAM_DEFAULT,
            "provider": {
                "type": LLM_TYPE,
                "base_url": LLM_BASE_URL,
                "api_key": LLM_API_KEY,
                "model": MODEL_DEFAULT,
                "model_escalate": MODEL_ESCALATE,
                "prices": _prices_of(_CUSTOM_PRICES.get),
            },
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_overrides():
    """Если есть data/settings.json — перекрывает значения из .env."""
    if not SETTINGS_PATH.exists():
        return
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    global CACHE_TTL, STREAM_DEFAULT
    if data.get("cache_ttl") in ("5m", "1h"):
        CACHE_TTL = data["cache_ttl"]
    if isinstance(data.get("stream_default"), bool):
        STREAM_DEFAULT = data["stream_default"]
    if isinstance(data.get("provider"), dict):
        try:
            apply_provider(data["provider"], save=False)
        except ValueError:
            # a hand-edited file must not stop the app from starting
            pass


_KEY_HOST = host_of(base_url()) if LLM_API_KEY else ""
_load_overrides()
