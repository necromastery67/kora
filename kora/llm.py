# language: Python, file: kora/llm.py
# LLM client for two wire protocols, plus an offline demo mode.
#   anthropic: POST {base}/v1/messages        headers x-api-key, anthropic-version
#   openai:    POST {base}/chat/completions   header Authorization: Bearer
# Both adapters yield the same events, so chat() and stream_chat() look the same to callers.
import asyncio
import json
import httpx
from . import config

ANTHROPIC_VERSION = "2023-06-01"
CACHE_WRITE_MULT = {"5m": 1.25, "1h": 2.0}
CACHE_READ_MULT = 0.10
TIMEOUT = httpx.Timeout(120.0, connect=10.0)


# ---------- pricing ----------
def _price(model, tin, tout, cache_read, cache_write, ttl):
    """Cost in USD, or None when this model has no price configured."""
    p = config.price_for(model)
    if p is None:
        return None
    ttl = ttl if ttl in CACHE_WRITE_MULT else "5m"
    cost = (tin / 1_000_000) * p["in"]
    cost += (tout / 1_000_000) * p["out"]
    cost += (cache_read / 1_000_000) * p["in"] * CACHE_READ_MULT
    cost += (cache_write / 1_000_000) * p["in"] * CACHE_WRITE_MULT[ttl]
    return round(cost, 6)


def price_usage(usage):
    cost = _price(usage.model, usage.tin, usage.tout,
                  usage.cache_read, usage.cache_write, usage.ttl)
    usage.cost = cost or 0.0
    usage.cost_known = cost is not None
    return usage.cost


def _apply_usage(usage, us):
    """Apply a usage report: Anthropic field names, or the normalized tin/tout/cache_* ones."""
    if not us:
        return
    fields = {"input_tokens": "tin", "output_tokens": "tout",
              "cache_read_input_tokens": "cache_read", "cache_creation_input_tokens": "cache_write",
              "tin": "tin", "tout": "tout", "cache_read": "cache_read", "cache_write": "cache_write",
              "stop_reason": "stop_reason"}
    for src, dst in fields.items():
        if src in us:
            setattr(usage, dst, us[src])


def operator_note(name):
    if not name:
        return None
    return (f"Администратора, который ведёт этот чат, зовут {name}. "
            "Когда представляешься клиенту, называй это имя.")


# ---------- adapters ----------
# Each adapter streams ("text", str) and ("usage", dict) events, and answers
# complete() with (text, usage dict). HTTP failures raise RuntimeError.
class _UnsupportedParam(Exception):
    """A 400 naming a parameter this provider does not know: retry without it."""
    def __init__(self, param):
        super().__init__(param)
        self.param = param


# what the common failures mean for the user, added after the provider's own message
STATUS_HINTS = {
    401: "проверьте API-ключ",
    403: "этот ключ не даёт доступа к такой модели",
    404: "проверьте адрес API и имя модели",
    429: "превышен лимит запросов или закончился баланс",
}


def _brief(body: str) -> str:
    """The provider's own message when it sent JSON, else the raw text."""
    try:
        data = json.loads(body)
    except ValueError:
        return body.strip()[:300]
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        err = err.get("message") or err
    return (str(err) if err else body.strip())[:300]


def _http_error(status: int, body: str) -> Exception:
    if status == 400:
        low = body.lower()
        if "max_tokens" in low and "max_completion_tokens" in low:
            return _UnsupportedParam("max_tokens")   # reasoning models want the limit under another name
        if "stream_options" in low:
            return _UnsupportedParam("stream_options")
    hint = STATUS_HINTS.get(status)
    return RuntimeError(f"API {status}: {_brief(body)}" + (f" — {hint}" if hint else ""))


def _drop_param(payload: dict, param: str):
    if param == "max_tokens":
        payload["max_completion_tokens"] = payload.pop("max_tokens")
    else:
        payload.pop(param, None)


class _Provider:
    def __init__(self, target: dict | None = None, max_tokens: int | None = None):
        # target and max_tokens override the active settings; the connection test uses both
        self._url = (target or {}).get("base_url")
        self._key = (target or {}).get("api_key")
        self._max_tokens = max_tokens or config.MAX_TOKENS

    def base_url(self) -> str:
        return (self._url if self._url is not None else config.base_url()).rstrip("/")

    def api_key(self) -> str:
        return self._key if self._key is not None else config.LLM_API_KEY

    @staticmethod
    def messages(history):
        return [{"role": m["role"], "content": m["content"]}
                for m in history if m["role"] in ("user", "assistant")]

    def _extras(self, mode_note, operator_name):
        return [x for x in (operator_note(operator_name), mode_note) if x]


class _Anthropic(_Provider):
    def _headers(self):
        return {
            "x-api-key": self.api_key(),
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    def _payload(self, history, system, model, ttl, stream, mode_note, operator_name):
        # Regulations stay the cached prefix. The operator's name and the mode text come
        # after the breakpoint, so they do not invalidate the cache.
        blocks = [{"type": "text", "text": system,
                   "cache_control": {"type": "ephemeral", "ttl": ttl}}]
        for extra in self._extras(mode_note, operator_name):
            blocks.append({"type": "text", "text": extra})
        return {
            "model": model,
            "max_tokens": self._max_tokens,
            "system": blocks,
            "messages": self.messages(history),
            "stream": stream,
        }

    async def complete(self, history, system, model, ttl, mode_note, operator_name):
        payload = self._payload(history, system, model, ttl, False, mode_note, operator_name)
        url = self.base_url() + "/v1/messages"
        async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
            r = await cli.post(url, headers=self._headers(), json=payload)
        if r.status_code >= 400:
            raise _http_error(r.status_code, r.text)
        try:
            data = r.json()
        except json.JSONDecodeError as e:
            raise RuntimeError(f"API: не json ({e})")
        usage = dict(data.get("usage") or {})
        if data.get("stop_reason"):
            usage["stop_reason"] = data["stop_reason"]
        parts = []
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts), usage

    async def stream(self, history, system, model, ttl, mode_note, operator_name):
        payload = self._payload(history, system, model, ttl, True, mode_note, operator_name)
        url = self.base_url() + "/v1/messages"
        async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
            async with cli.stream("POST", url, headers=self._headers(), json=payload) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise _http_error(r.status_code, body.decode("utf-8", "replace"))
                ev = None
                async for line in r.aiter_lines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:"):
                        raw = line[5:].strip()
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        kind = ev or data.get("type")
                        if kind == "content_block_delta":
                            d = data.get("delta", {})
                            if d.get("type") == "text_delta":
                                yield ("text", d.get("text", ""))
                        elif kind == "message_start":
                            yield ("usage", data.get("message", {}).get("usage") or {})
                        elif kind == "message_delta":
                            u = dict(data.get("usage") or {})
                            reason = (data.get("delta") or {}).get("stop_reason")
                            if reason:
                                u["stop_reason"] = reason
                            yield ("usage", u)


def _usage_openai(u) -> dict:
    """OpenAI counts cached tokens inside prompt_tokens; Kora keeps them apart, like Anthropic does."""
    if not u:
        return {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return {
        "tin": max((u.get("prompt_tokens") or 0) - cached, 0),
        "tout": u.get("completion_tokens") or 0,
        "cache_read": cached,
        "cache_write": 0,
    }


def _as_text(content) -> str:
    if isinstance(content, list):   # a few providers answer with content parts
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


class _OpenAI(_Provider):
    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key()}", "content-type": "application/json"}

    def _payload(self, history, system, model, ttl, stream, mode_note, operator_name):
        text = system
        for extra in self._extras(mode_note, operator_name):
            text += "\n\n" + extra
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": text}] + self.messages(history),
            "max_tokens": self._max_tokens,
            "stream": stream,
        }
        if stream:
            # without this the stream ends with no token counts
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def _post(self, cli, url, payload):
        """POST, retrying without each parameter the provider does not know (one retry per parameter)."""
        dropped = set()
        while True:
            r = await cli.post(url, headers=self._headers(), json=payload)
            if r.status_code < 400:
                return r
            err = _http_error(r.status_code, r.text)
            if not isinstance(err, _UnsupportedParam) or err.param in dropped:
                raise err
            dropped.add(err.param)
            payload = dict(payload)
            _drop_param(payload, err.param)

    async def complete(self, history, system, model, ttl, mode_note, operator_name):
        payload = self._payload(history, system, model, ttl, False, mode_note, operator_name)
        url = self.base_url() + "/chat/completions"
        async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
            r = await self._post(cli, url, payload)
        try:
            data = r.json()
        except json.JSONDecodeError as e:
            raise RuntimeError(f"API: не json ({e})")
        choice = (data.get("choices") or [{}])[0]
        usage = _usage_openai(data.get("usage"))
        if choice.get("finish_reason"):
            usage["stop_reason"] = choice["finish_reason"]
        return _as_text((choice.get("message") or {}).get("content")), usage

    async def stream(self, history, system, model, ttl, mode_note, operator_name):
        payload = self._payload(history, system, model, ttl, True, mode_note, operator_name)
        dropped = set()
        while True:
            try:
                async for ev in self._events(payload):
                    yield ev
                return
            except _UnsupportedParam as e:
                if e.param in dropped:
                    raise RuntimeError(f"API 400: провайдер не принял запрос ({e.param})") from e
                dropped.add(e.param)
                payload = dict(payload)
                _drop_param(payload, e.param)

    async def _events(self, payload):
        url = self.base_url() + "/chat/completions"
        async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
            async with cli.stream("POST", url, headers=self._headers(), json=payload) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise _http_error(r.status_code, body.decode("utf-8", "replace"))
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    choice = (data.get("choices") or [{}])[0]
                    text = _as_text((choice.get("delta") or {}).get("content"))
                    if text:
                        yield ("text", text)
                    if choice.get("finish_reason"):
                        yield ("usage", {"stop_reason": choice["finish_reason"]})
                    if data.get("usage"):
                        yield ("usage", _usage_openai(data["usage"]))


def _adapter(target: dict | None = None, max_tokens: int | None = None) -> _Provider:
    kind = (target or {}).get("type") or config.LLM_TYPE
    return _OpenAI(target, max_tokens) if kind == "openai" else _Anthropic(target, max_tokens)


# ---------- demo mode ----------
DEMO_REPLY = (
    "[ЧЕРНОВИК КЛИЕНТУ]\n"
    "Здравствуйте! Спасибо за обращение. Проверю ваш вопрос и вернусь с ответом до {{срок}}.\n\n"
    "[НУЖНО ПРОВЕРИТЬ В CRM]\n"
    "- Это пример ответа: API-ключ не задан, Kora работает в демо-режиме.\n"
    "- Добавьте ключ в настройках (кнопка ⚙), чтобы ответы составлялись по вашим регламентам."
)


async def _stream_demo(history, system, model):
    assistant_count = sum(1 for m in history if m["role"] == "assistant")
    base_tokens = len(system) // 4
    cache_write = base_tokens if assistant_count == 0 else 0
    cache_read = 0 if assistant_count == 0 else base_tokens
    yield ("usage", {"input_tokens": base_tokens, "cache_read_input_tokens": cache_read,
                     "cache_creation_input_tokens": cache_write})
    for tok in DEMO_REPLY.split(" "):
        await asyncio.sleep(0.02)
        yield ("text", tok + " ")
    yield ("usage", {"output_tokens": len(DEMO_REPLY) // 4, "stop_reason": "end_turn"})


# ---------- public ----------
class Usage:
    __slots__ = ("model", "tin", "tout", "cache_read", "cache_write", "ttl", "cost", "cost_known",
                 "stub", "stop_reason")
    def __init__(self, model, ttl, stub):
        self.model = model
        self.tin = 0
        self.tout = 0
        self.cache_read = 0
        self.cache_write = 0
        self.ttl = ttl
        self.cost = 0.0
        self.cost_known = True
        self.stub = stub
        self.stop_reason = None

    def as_dict(self):
        return {
            "model": self.model,
            "tin": self.tin,
            "tout": self.tout,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "cache_hit": self.cache_read > 0,
            "cost": self.cost,
            "cost_known": self.cost_known,
            "stub": self.stub,
            "stop_reason": self.stop_reason,
        }


async def stream_chat(sid, history, system, model, ttl, usage: Usage, mode_note=None, operator_name=None):
    """Yield text chunks. Fills usage even if the caller cancels mid-stream."""
    src = (_stream_demo(history, system, model) if usage.stub
           else _adapter().stream(history, system, model, ttl, mode_note, operator_name))
    try:
        async for kind, value in src:
            if kind == "text":
                yield value
            elif kind == "usage":
                _apply_usage(usage, value)
    finally:
        price_usage(usage)


def _result(text, usage):
    out = usage.as_dict()
    out["text"] = text
    return out


async def chat(sid, history, system, model, ttl, mode_note=None, stream=True, operator_name=None):
    """Shape: {text, model, tin, tout, cache_*, cost, stub, stop_reason} or {error}."""
    usage = Usage(model=model, ttl=ttl, stub=config.demo_mode())
    if not stream and not usage.stub:
        try:
            text, report = await _adapter().complete(history, system, model, ttl, mode_note, operator_name)
        except RuntimeError as e:
            return {"error": str(e)}
        _apply_usage(usage, report)
        price_usage(usage)
        return _result(text, usage)
    chunks = []
    try:
        async for c in stream_chat(sid, history, system, model, ttl, usage, mode_note, operator_name):
            chunks.append(c)
    except RuntimeError as e:
        return {"error": str(e)}
    return _result("".join(chunks), usage)


async def probe(target: dict) -> dict:
    """Tiny request against provider fields that may not be saved yet. Never raises."""
    try:
        text, _ = await _adapter(target, max_tokens=64).complete(
            [{"role": "user", "content": "Ответь одним словом: ок"}],
            "Ты проверка связи. Ответь коротко.", target["model"], "5m", None, None)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"API: нет соединения ({e.__class__.__name__})"}
    return {"ok": True, "reply": text.strip()[:80]}
