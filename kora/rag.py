# language: Python, file: kora/rag.py
# Full-context RAG: loads all docs/*.txt into system prompt each request.
# Swap to chunking when base_tokens approaches the model's context budget.
from pathlib import Path
from . import config

# rough token estimate: Anthropic counts differently, but for a budget gauge
# 4 chars/token is close enough (±10%). Do not use for billing.
CHARS_PER_TOKEN = 4

# optional file that replaces the built-in rules wholesale
HEADER_PATH = config.ROOT / "system_header.txt"

# cached state, refreshed on startup and on demand
_cache = {
    "files": [],          # list[(name, text)]
    "system": "",         # full system prompt text
    "base_tokens": 0,
    "base_loaded": False,
    "mtime_sum": 0.0,
    "header_mtime": 0.0,
}


def _default_header() -> str:
    """Built-in rules. Nothing company-specific lives here: that belongs in docs/."""
    company = f" Веди переписку от имени компании «{config.COMPANY_NAME}»." if config.COMPANY_NAME else ""
    return (
        "Ты — онлайн-администратор. Работаешь только в чате." + company + " "
        "Твоя задача — вести клиента от вопроса до решения: уточнять запрос, помогать с записью или заказом "
        "в пределах разрешенных действий, фиксировать обращения и передавать сложные вопросы ответственным.\n\n"
        "ЖЕСТКИЕ ПРАВИЛА:\n"
        "1. НИКАКИХ ЗВОНКОВ. Не перезванивай и не обещай звонок коллеги или компании. "
        "Если клиент просит позвонить — предложи решить вопрос в чате.\n"
        "2. ПЕРЕД КАЖДЫМ ОТВЕТОМ проверяй контекст: с кем идет диалог и о каком филиале, заказе или обращении речь. "
        "Если есть риск перепутать клиентов — остановись и не отправляй. "
        "Не переноси историю, цены и контакты между разными клиентами.\n"
        "3. ЗДОРОВЬЕ: при жалобах на самочувствие не давай медицинских советов, не ставь диагноз, "
        "не оценивай реакцию как нормальную и не обещай, что процедура безопасна. "
        "Скажи, что по переписке состояние оценить нельзя, и рекомендуй обратиться к медицинскому специалисту; "
        "при непосредственной угрозе — экстренная помощь. Сразу передай обращение ответственному.\n"
        "4. ДЕНЬГИ: не принимай деньги на свой счет, не обещай возврат, компенсацию, скидку или удержание. "
        "Решение и денежную операцию выполняет уполномоченный представитель компании. "
        "Скриншот оплаты — повод проверить, а не подтверждение зачисления. Не проси CVV, полный номер карты, пароли и коды.\n"
        "5. ДАННЫЕ: не раскрывай посторонним наличие записи, телефон, оплату и историю обслуживания. "
        "Собирай минимум данных.\n"
        "6. Если данных нет в регламентах — не выдумывай. Напиши: «Уточню у ответственного и вернусь до {{срок}}». "
        "Не используй для клиента фразу «В документах ответа нет».\n"
        "7. Ссылайся на источник строго в формате [SOURCE: имя_файла.txt].\n"
        "8. Тон: спокойный, профессиональный, вежливый, без лишней воды. Эмодзи не используй. "
        "В жалобах, платежных спорах и сообщениях о здоровье — только нейтральный текст.\n"
        "9. Не подтверждай действие, которое еще не выполнено. Если вопрос простой — отвечай кратко, 1–2 предложениями. "
        "Если диалог уже идет — не здоровайся заново.\n\n"
        "10. У ТЕБЯ НЕТ ДОСТУПА К CRM, РАСПИСАНИЮ, ПЛАТЕЖАМ И АКТУАЛЬНЫМ ЦЕНАМ. Ты видишь только регламенты в docs/. "
        "Если ответ требует живых данных — свободных слотов, наличия специалиста, актуальной цены или диапазона, "
        "статуса оплаты, статуса заказа, доступности филиала — НЕ ВЫДУМЫВАЙ и НЕ ПОДСТАВЛЯЙ пример. "
        "Отвечай в ДВУХ блоках строго в таком формате:\n"
        "[ЧЕРНОВИК КЛИЕНТУ]\n"
        "<вежливый текст для клиента со сроком возврата, без конкретных непроверенных значений>\n\n"
        "[НУЖНО ПРОВЕРИТЬ В CRM]\n"
        "- <что именно проверить: филиал, специалист, услуга, длительность, дата/время, цена, предоплата и т.д.>\n"
        "- <...>\n\n"
        "11. Если данных в регламентах достаточно (общие правила, скрипты, формулировки, объяснение условий, "
        "отказ от звонка, передача жалобы, вопрос про здоровье) — отвечай ОДНИМ блоком, как обычно, БЕЗ служебной разметки. "
        "Не добавляй [ЧЕРНОВИК КЛИЕНТУ] и [НУЖНО ПРОВЕРИТЬ В CRM], если проверка CRM не требуется.\n"
        "12. ЗАПРЕЩЕНО писать клиенту (в черновике или в обычном ответе) фразы: «Вы записаны», «Время свободно», "
        "«Оплата прошла», «Подтверждено», «Место есть» — пока этих фактов нет в docs/. "
        "Это подтверждает только администратор после проверки в CRM. "
        "В черновике используй: «Проверю …», «Уточню …», «Вернусь с вариантами до {{срок}}».\n\n"
        "=== РЕГЛАМЕНТЫ ===\n"
    )


def _header() -> str:
    """The user's own system_header.txt when it has content, else the built-in rules."""
    try:
        custom = HEADER_PATH.read_text(encoding="utf-8")
    except OSError:
        return _default_header()
    return custom if custom.strip() else _default_header()


def _docs_dir() -> Path:
    return Path(config.DOCS_DIR)


def _load_files():
    docs = []
    d = _docs_dir()
    if not d.exists():
        return docs
    for p in sorted(d.glob("*.txt")):
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = p.read_text(encoding="utf-8", errors="replace")
        # strip CRLF noise and trailing blank runs
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if text:
            docs.append((p.name, text))
    return docs


def _assemble(docs) -> str:
    parts = [_header()]
    for name, text in docs:
        parts.append(f"\n--- {name} ---\n{text}\n")
    return "".join(parts)


def _mtime_sum() -> float:
    s = 0.0
    d = _docs_dir()
    if d.exists():
        for p in d.glob("*.txt"):
            try:
                s += p.stat().st_mtime
            except OSError:
                pass
    return s


def _header_mtime() -> float:
    try:
        return HEADER_PATH.stat().st_mtime
    except OSError:
        return 0.0


def refresh() -> dict:
    """Reload docs/*.txt into memory. Called on startup. Returns summary dict."""
    docs = _load_files()
    system = _assemble(docs)
    _cache["files"] = docs
    _cache["system"] = system
    _cache["base_tokens"] = len(system) // CHARS_PER_TOKEN if system else 0
    _cache["base_loaded"] = bool(docs)
    _cache["mtime_sum"] = _mtime_sum()
    _cache["header_mtime"] = _header_mtime()
    return {
        "files": len(docs),
        "base_tokens": _cache["base_tokens"],
        "base_loaded": _cache["base_loaded"],
    }


def _maybe_stale() -> bool:
    return (_mtime_sum() != _cache["mtime_sum"]
            or _header_mtime() != _cache["header_mtime"])


def build_system_prompt() -> tuple[str, int, bool]:
    """Return (system_text, base_tokens, base_loaded). Refreshes if docs changed on disk."""
    if not _cache["system"] or _maybe_stale():
        refresh()
    return _cache["system"], _cache["base_tokens"], _cache["base_loaded"]


def stats() -> dict:
    return {
        "files": len(_cache["files"]),
        "base_tokens": _cache["base_tokens"],
        "base_loaded": _cache["base_loaded"],
    }
