# language: Python, file: kora/main.py
# FastAPI: name entry, chat, stream, escalate, dialogs, settings
import asyncio, base64, hashlib, hmac, json, secrets, time
from pathlib import Path
from fastapi import FastAPI, Form, HTTPException, Cookie
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from . import config, db, rag, llm

# no framework pages: everything here, the API description included, sits behind the name
app = FastAPI(title="Kora", docs_url=None, redoc_url=None, openapi_url=None)
db.init()
rag.refresh()

STATIC = config.STATIC_DIR
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

SESSION_TTL = 14 * 24 * 3600
NAME_MAX = 40

NOTE_SAFE = (
    "Отвечай максимально осторожно, без домыслов. "
    "Если факта нет в регламентах — скажи об этом прямо. "
    "Не используй общие знания, не додумывай детали."
)
NOTE_GENERAL = (
    "Регламенты выше — основной источник. Если в них нет ответа, "
    "ответь по общим знаниям и явно пометь, что это общие знания, а не регламент."
)
NOTE_ESCALATE = (
    "Предыдущий ответ был сгенерирован более слабой моделью. "
    "Перепиши последний ответ ассистента лучше: глубже, точнее, по регламентам. "
    "Не повторяй его дословно, но сохрани суть, если она верна."
)
NOTE_ESCALATE_GAP = (
    "Предыдущий ответ сказал, что в регламентах нет информации. "
    "Ответь по общим знаниям, но пометь, что это не из регламента. "
    "Будь максимально осторожен и не выдумывай фактов."
)


# --- the session cookie carries the operator's name, signed ---
def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _unb64(text: str) -> str:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8")


def _sign(payload: str) -> str:
    return hmac.new(config.session_secret(), payload.encode(), hashlib.sha256).hexdigest()


def _issue(name: str) -> str:
    payload = f"{_b64(name)}.{int(time.time()) + SESSION_TTL}"
    return f"{payload}.{_sign(payload)}"


def check_auth(session: str | None) -> str | None:
    """The operator's name if the cookie is signed and not expired, else None."""
    if not session or session.count(".") != 2:
        return None
    name_b64, exp_s, sig = session.split(".")
    if not hmac.compare_digest(sig.encode(), _sign(f"{name_b64}.{exp_s}").encode()):
        return None
    try:
        exp, name = int(exp_s), _unb64(name_b64).strip()
    except ValueError:   # bad expiry or not valid base64/utf-8
        return None
    if exp <= int(time.time()) or not name:
        return None
    return name[:NAME_MAX]


def require_name(session: str | None) -> str:
    name = check_auth(session)
    if not name:
        raise HTTPException(401)
    return name


def _usage_payload(res, base_tokens, base_loaded):
    return {
        "text": res["text"],
        "model": res["model"],
        "cache_hit": res["cache_hit"],
        "cache_read": res.get("cache_read") or 0,
        "cache_write": res.get("cache_write") or 0,
        "cost": res["cost"],
        "cost_known": res.get("cost_known", True),
        "base_tokens": base_tokens,
        "base_loaded": base_loaded,
        "stub": res["stub"],
        "tin": res.get("tin") or 0,
        "tout": res.get("tout") or 0,
        "stop_reason": res.get("stop_reason"),
    }


def _pick_model(payload: dict) -> str:
    """Only the models named in the settings may be used, whatever the client asks for."""
    model = payload.get("model") or config.MODEL_DEFAULT
    if config.demo_mode():
        return model or "demo"   # nothing is sent anywhere without a key
    if not model:
        raise HTTPException(400, "модель не задана — укажите её в настройках")
    if model not in config.models():
        raise HTTPException(400, "модель не разрешена в настройках")
    return model


def _new_sid() -> str:
    sid = secrets.token_hex(4)  # 8 hex chars: 4 collided too easily once dialogs pile up
    while db.session_exists(sid):
        sid = secrets.token_hex(4)
    return sid


# --- pages ---
@app.get("/", response_class=HTMLResponse)
async def index(kora_session: str | None = Cookie(None)):
    if not check_auth(kora_session):
        return RedirectResponse("/login")
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))

@app.get("/login", response_class=HTMLResponse)
async def name_page():
    return HTMLResponse("""
<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Kora — вход</title>
<link rel="stylesheet" href="/static/app.css"></head><body class="login-page">
<form method="post" action="/login" class="login-box">
  <div class="brand">Kora</div>
  <label>ваше имя <input name="name" maxlength="40" autocomplete="nickname" autofocus required></label>
  <button type="submit">начать</button>
</form></body></html>
""")

@app.post("/login")
async def name_submit(name: str = Form(...)):
    name = " ".join(name.split())[:NAME_MAX]
    if not name:
        return RedirectResponse("/login", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        "kora_session", _issue(name),
        httponly=True, samesite="lax", max_age=SESSION_TTL,
    )
    return resp

@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("kora_session")
    return resp

# --- api ---
@app.delete("/api/sessions/{sid}")
async def api_delete_session(sid: str, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    db.delete_session(sid)
    return {"ok": True}

@app.get("/api/sessions")
async def api_sessions(q: str | None = None, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    if q and q.strip():
        return db.search_sessions(q.strip())
    return db.list_sessions()

@app.post("/api/sessions")
async def api_new_session(kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    sid = _new_sid()
    db.create_session(sid)
    return {"id": sid}

@app.get("/api/sessions/{sid}")
async def api_session(sid: str, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    return {"id": sid, "messages": db.get_messages(sid)}

@app.put("/api/sessions/{sid}/name")
async def api_rename_session(sid: str, payload: dict, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    name = payload.get("name", "").strip()
    db.rename_session(sid, name)
    return {"ok": True, "name": name}

@app.get("/api/status")
async def api_status(kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    system, base_tokens, base_loaded = rag.build_system_prompt()
    return {
        "operator_name": name,
        "models": config.models(),
        "model_default": config.MODEL_DEFAULT,
        "model_escalate": config.MODEL_ESCALATE,
        "provider_type": config.LLM_TYPE,
        "base_tokens": base_tokens, "base_loaded": base_loaded,
        "cache_ttl": config.CACHE_TTL,
        "stream_default": config.STREAM_DEFAULT, "stub": config.demo_mode(),
        "context_limit": config.CONTEXT_LIMIT, "max_tokens": config.MAX_TOKENS,
        "spent_today": db.total_cost_today()}

def _finish(sid, res, base_tokens, base_loaded, status):
    history = db.get_messages(sid)
    if history and history[-1]["role"] == "assistant":
        db.replace_last_assistant(sid, res["text"], res["model"], res["cache_hit"], res["cost"])
    else:
        db.add_message(sid, "assistant", res["text"], res["model"], res["cache_hit"], res["cost"])
    db.log_request(sid, res["model"], status, res["tin"], res["tout"], res["cache_hit"], res["cost"])
    return _usage_payload(res, base_tokens, base_loaded)

@app.post("/api/chat")
async def api_chat(payload: dict, kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    sid = payload["session_id"]
    user_msg = payload["message"]
    model = _pick_model(payload)
    system, base_tokens, base_loaded = rag.build_system_prompt()
    db.add_user_turn(sid, user_msg, reuse_if_same=False)
    history = db.get_messages(sid)
    try:
        res = await llm.chat(sid, history, system, model, config.CACHE_TTL,
                             stream=False, operator_name=name)
    except asyncio.CancelledError:
        db.delete_trailing_user_message(sid)
        raise
    if "error" in res:
        db.log_request(sid, model, res["error"], 0, 0, False, 0)
        return {"error": res["error"], "status": res.get("status")}
    db.add_message(sid, "assistant", res["text"], res["model"], res["cache_hit"], res["cost"])
    db.log_request(sid, res["model"], "ok", res["tin"], res["tout"], res["cache_hit"], res["cost"])
    return _usage_payload(res, base_tokens, base_loaded)


@app.post("/api/chat/safe")
async def api_chat_safe(payload: dict, kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    return await _chat_mode(payload, "safe", name)


@app.post("/api/chat/general")
async def api_chat_general(payload: dict, kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    return await _chat_mode(payload, "general", name)


async def _chat_mode(payload: dict, mode: str, name: str):
    sid = payload["session_id"]
    user_msg = payload["message"]
    model = _pick_model(payload)
    note = NOTE_SAFE if mode == "safe" else NOTE_GENERAL
    db.add_user_turn(sid, user_msg, reuse_if_same=True)
    history = db.get_messages(sid)
    system, base_tokens, base_loaded = rag.build_system_prompt()
    res = await llm.chat(sid, history, system, model, config.CACHE_TTL,
                         mode_note=note, stream=False, operator_name=name)
    if "error" in res:
        return {"error": res["error"]}
    return _finish(sid, res, base_tokens, base_loaded, mode)

def _persist_partial(sid, full, usage):
    text = "".join(full).strip()
    llm.price_usage(usage)
    if not text:
        db.delete_trailing_user_message(sid)
        return
    shown = text + " [остановлено]"
    cache_hit = usage.cache_read > 0
    db.add_message(sid, "assistant", shown, usage.model, cache_hit, usage.cost)
    db.log_request(sid, usage.model, "stopped", usage.tin, usage.tout, cache_hit, usage.cost)

@app.post("/api/chat/stream")
async def api_chat_stream(payload: dict, kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    sid = payload["session_id"]
    user_msg = payload["message"]
    model = _pick_model(payload)
    system, base_tokens, base_loaded = rag.build_system_prompt()
    db.add_user_turn(sid, user_msg, reuse_if_same=False)
    history = db.get_messages(sid)

    async def gen():
        full = []
        usage = llm.Usage(model=model, ttl=config.CACHE_TTL, stub=config.demo_mode())
        completed = False
        try:
            async for chunk in llm.stream_chat(sid, history, system, model, config.CACHE_TTL, usage,
                                               operator_name=name):
                full.append(chunk)
                yield f"data: {json.dumps({'text': chunk}, ensure_ascii=False)}\n\n"
            text = "".join(full)
            cache_hit = usage.cache_read > 0
            db.add_message(sid, "assistant", text, usage.model, cache_hit, usage.cost)
            db.log_request(sid, usage.model, "ok", usage.tin, usage.tout, cache_hit, usage.cost)
            completed = True
            yield "data: " + json.dumps({
                "done": True, "model": usage.model,
                "base_tokens": base_tokens, "base_loaded": base_loaded,
                "stub": usage.stub, "cost": usage.cost, "cost_known": usage.cost_known,
                "tin": usage.tin, "tout": usage.tout,
                "cache_read": usage.cache_read, "cache_write": usage.cache_write,
                "cache_hit": cache_hit, "stop_reason": usage.stop_reason,
            }, ensure_ascii=False) + "\n\n"
        except RuntimeError as e:
            db.log_request(sid, model, str(e), usage.tin, usage.tout, usage.cache_read > 0, usage.cost)
            text = "".join(full).strip()
            if text:
                db.add_message(sid, "assistant", text, usage.model, usage.cache_read > 0, usage.cost)
            completed = True
            yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            yield "data: " + json.dumps({"done": True, "model": model, "error": True}) + "\n\n"
        finally:
            if not completed:
                _persist_partial(sid, full, usage)

    return StreamingResponse(gen(), media_type="text/event-stream")

@app.post("/api/escalate")
async def api_escalate(payload: dict, kora_session: str | None = Cookie(None)):
    name = require_name(kora_session)
    sid = payload["session_id"]
    model = config.MODEL_ESCALATE
    if not model:
        return {"error": "модель для «улучшить» не задана в настройках"}
    history = db.get_messages(sid)
    base_system, base_tokens, base_loaded = rag.build_system_prompt()
    last_assistant = next((m for m in reversed(history) if m["role"] == "assistant"), None)
    if last_assistant and "в документах ответа нет" in (last_assistant["content"] or "").lower():
        note = NOTE_ESCALATE_GAP
    else:
        note = NOTE_ESCALATE
    res = await llm.chat(sid, history, base_system, model, config.CACHE_TTL,
                         mode_note=note, stream=False, operator_name=name)
    if "error" in res:
        return {"error": res["error"]}
    return _finish(sid, res, base_tokens, base_loaded, "escalate")

@app.get("/api/settings")
async def api_settings(kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    return {"model_default": config.MODEL_DEFAULT, "cache_ttl": config.CACHE_TTL,
            "stream_default": config.STREAM_DEFAULT, "provider": config.provider_public()}

@app.post("/api/settings")
async def api_settings_update(payload: dict, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    ttl = payload.get("cache_ttl", config.CACHE_TTL)
    stream = payload.get("stream_default", config.STREAM_DEFAULT)
    if ttl not in ("5m", "1h"):
        raise HTTPException(400, "cache_ttl must be 5m or 1h")
    provider = payload.get("provider")
    if provider is not None and not isinstance(provider, dict):
        raise HTTPException(400, "provider must be an object")
    try:
        if provider is not None:
            config.apply_provider(provider, save=False)
    except ValueError as e:
        raise HTTPException(400, str(e))
    config.CACHE_TTL = ttl
    config.STREAM_DEFAULT = bool(stream)
    config.save_settings()
    return {"ok": True, "cache_ttl": config.CACHE_TTL, "stream_default": config.STREAM_DEFAULT}

@app.post("/api/settings/test")
async def api_settings_test(payload: dict, kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    try:
        target = config.probe_target(payload.get("provider") or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    t0 = time.perf_counter()
    result = await llm.probe(target)
    return {**result, "latency_ms": int((time.perf_counter() - t0) * 1000)}

@app.get("/api/docs")
async def api_docs(kora_session: str | None = Cookie(None)):
    require_name(kora_session)
    files = []
    d = Path(config.DOCS_DIR)
    if d.exists():
        for p in sorted(d.glob("*.txt")):
            try:
                files.append(f"=== {p.name} ===\n{p.read_text(encoding='utf-8')}\n")
            except Exception:
                pass
    return {"text": "\n".join(files)}
