// language: JavaScript, file: static/app.js
// Kora front: gated by the name cookie; talks to /api/*; SSE parser for /api/chat/stream.

// ---------- templates seed ----------
// Neutral starter templates; a browser that already has templates keeps them.
const KORA_TEMPLATES = [
  { id: "greet",      title: "Приветствие",           text: "Здравствуйте! Меня зовут {{имя_администратора}}, я онлайн-консультант {{название_компании}}. Чем могу помочь?" },
  { id: "clarify",    title: "Уточнить запрос",        text: "Уточните, пожалуйста, {{вопрос}}?" },
  { id: "will_check", title: "Уточню и вернусь",       text: "Уточню {{вопрос}} у {{ответственный}} и вернусь до {{срок}}." },
  { id: "handover",   title: "Передаю ответственному", text: "Передаю ваше обращение ответственному специалисту. Вернусь с ответом до {{срок}}." },
];

// seed once; user edits (delete/rename) must survive reloads
if (!localStorage.getItem("kora_templates_seeded_v1")) {
  localStorage.setItem("kora_templates", JSON.stringify(KORA_TEMPLATES));
  localStorage.setItem("kora_templates_seeded_v1", "1");
}

// ---------- provider presets ----------
// A preset names the protocol and the address; the key and the model names are the user's.
const PROVIDER_PRESETS = [
  { id: "anthropic",        label: "Anthropic (Claude)",          type: "anthropic", base_url: "https://api.anthropic.com" },
  { id: "openai",           label: "OpenAI",                      type: "openai",    base_url: "https://api.openai.com/v1" },
  { id: "deepseek",         label: "DeepSeek",                    type: "openai",    base_url: "https://api.deepseek.com" },
  { id: "openrouter",       label: "OpenRouter",                  type: "openai",    base_url: "https://openrouter.ai/api/v1" },
  { id: "gemini",           label: "Google Gemini",               type: "openai",    base_url: "https://generativelanguage.googleapis.com/v1beta/openai" },
  { id: "ollama",           label: "Ollama (на этом компьютере)", type: "openai",    base_url: "http://localhost:11434/v1" },
  { id: "custom-openai",    label: "другой (OpenAI-совместимый)",  type: "openai",    base_url: "" },
  { id: "custom-anthropic", label: "другой (Anthropic-протокол)",  type: "anthropic", base_url: "" },
];

const state = {
  sid: null,
  model: "",
  models: [],
  modelEscalate: "",
  providerType: "anthropic",
  operatorName: "",
  streaming: false,
  cacheHit: false,
  stub: true,
  costKnown: true,
  baseLoaded: null,
  startedAt: 0,
  msgEl: null,
  base_tokens: null,
  lastCost: 0,
  ctxTokens: 0,
  connected: true,
  spentToday: 0,
  stream: true,
  contextLimit: 1000000,
  abortController: null,
  templates: JSON.parse(localStorage.getItem("kora_templates") || "[]"),
};

const $ = (sel) => document.querySelector(sel);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

// ---------- boot ----------
async function boot() {
  const res = await fetch("/api/status");
  if (res.status === 401) { window.location.href = "/login"; return; }
  if (!res.ok) throw new Error("status " + res.status);
  const st = await res.json();
  state.stream = st.stream_default !== false;
  state.contextLimit = st.context_limit || 1000000;
  state.spentToday = st.spent_today || 0;
  state.cacheHit = false;
  applyRemoteStatus(st);
  renderStatus({ base_tokens: st.base_tokens, base_loaded: st.base_loaded, cost: 0, tin: 0, tout: 0 });

  const list = await fetch("/api/sessions").then((r) => r.json());
  renderSessions(list);
  const last = list[0];
  if (last) {
    await openSession(last.id);
  } else {
    await newSession();
  }
  wireComposer();
  wireEscalate();
  wireNewSession();
  wireSettings();
  wireSearch();
  wireModelSelect();
  wireTemplates();
  wireDocs();
  // a click on the name returns to the name screen
  $("#operator-name").onclick = () => { window.location.href = "/logout"; };
  window.addEventListener("focus", checkConnection);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") checkConnection();
  });
}

// what the server decides: the operator's name, the models, the provider
function applyRemoteStatus(st) {
  if (st.operator_name != null) {
    state.operatorName = st.operator_name;
    $("#operator-name").textContent = state.operatorName;
  }
  const models = Array.isArray(st.models) ? st.models.filter((m) => typeof m === "string" && m) : [];
  if (models.length && !models.includes(state.model)) state.model = models[0];
  state.models = models;
  state.modelEscalate = typeof st.model_escalate === "string" ? st.model_escalate : "";
  if (st.provider_type) state.providerType = st.provider_type;
  if (st.stub != null) state.stub = !!st.stub;

  const sel = $("#model-select");
  sel.innerHTML = "";
  for (const m of models) {
    const opt = new Option(shortModel(m), m);
    opt.title = m;
    sel.appendChild(opt);
  }
  sel.value = state.model;
  // one model is no choice; «улучшить» needs a second one
  sel.classList.toggle("hidden", models.length < 2);
  $("#escalate").classList.toggle("hidden", !state.modelEscalate);
  showTtlRow(state.providerType);
}

// the cache lifetime is an Anthropic-only setting
function showTtlRow(type) {
  const hidden = type === "openai";
  $("#row-ttl").classList.toggle("hidden", hidden);
  $("#ttl-hint").classList.toggle("hidden", hidden);
}

// the menu shows the short name; the API gets the full one
function shortModel(m) {
  const parts = m.split("/");
  return parts[parts.length - 1] || m;
}

// ---------- sessions ----------
function renderSessions(list) {
  const box = $("#session-list");
  if (!box) return;
  box.innerHTML = "";

  if (list.length === 0) {
    const empty = el("div", "empty-search", "> ничего не найдено");
    box.appendChild(empty);
    return;
  }
  for (const s of list) {
    const wrap = el("div", "session-wrap");

    const b = el("button", "session" + (s.id === state.sid ? " active" : ""), "");
    const title = el("div", "session-title", s.name || s.id);
    const preview = el("div", "session-preview", (s.last_msg || "").slice(0, 30) + ((s.last_msg || "").length > 30 ? "…" : ""));
    b.appendChild(title);
    b.appendChild(preview);

    b.title = s.id;
    b.onclick = () => openSession(s.id);

    b.ondblclick = async (e) => {
      e.preventDefault();
      const currentName = s.name || "";
      const newName = prompt("Название диалога:", currentName);
      if (newName === null) return;
      await fetch(`/api/sessions/${s.id}/name`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ name: newName.trim() }),
      });
      await reloadSessions();
    };

    const del = el("button", "session-del", "×");
    del.title = "удалить диалог";
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`Удалить диалог «${s.name || s.id}»?`)) return;
      await fetch(`/api/sessions/${s.id}`, { method: "DELETE" });
      if (state.sid === s.id) {
        const rest = await fetch("/api/sessions").then(r => r.json());
        if (rest.length) await openSession(rest[0].id);
        else await newSession();
      } else {
        renderSessions(await fetch("/api/sessions").then(r => r.json()));
      }
    };

    wrap.appendChild(b);
    wrap.appendChild(del);
    box.appendChild(wrap);
  }
}

async function reloadSessions() {
  const q = ($("#session-search") && $("#session-search").value || "").trim();
  const url = q ? "/api/sessions?q=" + encodeURIComponent(q) : "/api/sessions";
  const list = await fetch(url).then((r) => r.json());
  renderSessions(list);
  return list;
}

async function newSession() {
  const { id } = await fetch("/api/sessions", { method: "POST" }).then((r) => r.json());
  state.sid = id;
  state.startedAt = Date.now();
  state.cacheHit = false;
  state.lastCost = 0;
  state.ctxTokens = 0;
  renderSessions(await fetch("/api/sessions").then((r) => r.json()));
  clearMessages();
  showEmptyState();
  renderStatus({});
}

async function openSession(sid) {
  state.sid = sid;
  state.startedAt = Date.now();
  state.cacheHit = false;
  state.lastCost = 0;
  state.ctxTokens = 0;
  const data = await fetch(`/api/sessions/${sid}`).then((r) => r.json());
  clearMessages();
  if (data.messages.length === 0) {
    showEmptyState();
  } else {
    for (const m of data.messages) appendMessage(m.role, m.content, m.model);
    requestAnimationFrame(() => {
      const el = $("#messages");
      el.scrollTop = el.scrollHeight;
    });
  }
  renderSessions(await fetch("/api/sessions").then((r) => r.json()));
  renderStatus({});
}

// ---------- messages ----------
function showEmptyState() {
  const box = $("#messages");
  box.innerHTML = "";
  const wrap = el("div", "empty-state");
  wrap.appendChild(el("div", "empty-title", "Kora"));
  wrap.appendChild(el("div", "", `▸ диалог ${state.sid}`));
  wrap.appendChild(el("div", "empty-hint", "1. вставьте сообщение клиента в поле снизу и нажмите Enter"));
  wrap.appendChild(el("div", "empty-hint", "2. если под ответом есть блок «Проверить в CRM» — прочитайте его: это то, что нужно уточнить перед отправкой"));
  wrap.appendChild(el("div", "empty-hint", "3. нажмите «копировать»: в буфер попадёт чистый текст без ссылок на регламенты"));
  if (state.stub) {
    wrap.appendChild(el("div", "empty-warn", "▸ демо-режим: без API-ключа Kora отвечает примером. Ключ добавляется в настройках (⚙)"));
  }
  if (state.baseLoaded === false) {
    wrap.appendChild(el("div", "empty-warn", "▸ регламенты не найдены: положите файлы .txt в папку docs/ — по ним Kora отвечает на вопросы"));
  }
  box.appendChild(wrap);
}

function clearMessages() {
  $("#messages").innerHTML = "";
  state.msgEl = null;
}

function appendMessage(role, text, model) {
  const wrap = el("div", "msg " + role);
  const meta = el("div", "meta", "");

  if (role === "assistant") {
    const modelSpan = el("span", "model-name", model || "");
    meta.appendChild(modelSpan);

    const copyBtn = el("button", "copy-btn", "копировать");
    copyBtn.onclick = () => {
      const bodyEl = wrap.querySelector(".body");
      const text = cleanForClient(bodyEl.dataset.raw || bodyEl.textContent);
      navigator.clipboard.writeText(text).then(() => {
        copyBtn.textContent = "скопировано";
        setTimeout(() => (copyBtn.textContent = "копировать"), 1500);
      }, () => {
        copyBtn.textContent = "не удалось скопировать";
        setTimeout(() => (copyBtn.textContent = "копировать"), 2500);
      });
    };
    meta.appendChild(copyBtn);
  }

  const body = el("div", "body", "");
  wrap.appendChild(meta);
  wrap.appendChild(body);
  if (role === "assistant") setBody(body, text || "");
  else body.textContent = text || "";

  $("#messages").appendChild(wrap);
  if (role === "user") {
    const m = $("#messages");
    m.scrollTop = m.scrollHeight;
  } else {
    requestAnimationFrame(() => scrollToBottomIfNeeded($("#messages")));
  }
  return body;
}

// [SOURCE: …] points the operator to a regulation; the client gets the text without it
function cleanForClient(text) {
  const lines = [];
  for (const original of (text || "").split("\n")) {
    const line = original
      .replace(/[ \t]*\[SOURCE:\s*[^\]]*\][ \t]*/g, "\x00")             // a source becomes a mark
      .replace(/(\p{L}|\p{N})\x00(?=[^\s\x00\p{P}])/gu, "$1 ")          // between two words it leaves one space
      .replace(/\x00/g, "").replace(/[ \t]+$/, "");
    // a line that held nothing but sources goes away; an empty line is the author's paragraph break
    if (line.trim() || !original.includes("[SOURCE:")) lines.push(line);
  }
  return lines.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}

function placeholdersOf(text) {
  const found = [];
  for (const m of (text || "").matchAll(/\{\{[^}]+\}\}/g)) {
    if (!found.includes(m[0])) found.push(m[0]);
  }
  return found;
}

// ---------- composer ----------
function wireComposer() {
  const input = $("#input");
  const send = $("#send");
  const stopBtn = $("#stop-btn");

  input.addEventListener("input", () => {
    input.style.height = "auto";
    // Если текст пустой — ставим 44px, иначе считаем по контенту
    if (!input.value) {
      input.style.height = "44px";
    } else {
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    }
  });

  input.style.height = "44px";

  const doSend = async () => {
    const text = input.value.trim();
    if (!text || state.streaming) return;
    state.streaming = true;
    input.value = "";
    input.style.height = "44px";
    input.disabled = true;
    requestAnimationFrame(() => {
      const m = $("#messages");
      m.scrollTop = m.scrollHeight;
    });

    if (!$("#messages .msg")) $("#messages").innerHTML = "";

    appendMessage("user", text);
    const body = appendMessage("assistant", "");
    state.msgEl = body;
    send.disabled = true;
    if (stopBtn) stopBtn.classList.remove("hidden");
    state.cacheHit = false;
    const t0 = performance.now();
    try {
      if (state.stream) await streamChat(text, body);
      else await plainChat(text, body);
    } catch (e) {
      if (e.name === "AbortError") {
        setBody(body, "[остановлено]");
        return;
      }
      body.textContent = "ошибка: " + e.message;
    } finally {
      state.streaming = false;
      send.disabled = false;
      input.disabled = false;
      input.focus();
      if (stopBtn) stopBtn.classList.add("hidden");
      // the first message names the dialog
      reloadSessions().catch(() => {});
    }
  };

  send.onclick = doSend;
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      doSend();
    }
  });

    if (stopBtn) {
    stopBtn.onclick = () => {
      if (state.abortController) state.abortController.abort();
    };
  }
}

// ---------- SSE ----------
// FastAPI errors carry {"detail": "..."}; show that instead of raw JSON
async function httpError(res) {
  let detail = "";
  try { detail = (await res.json()).detail || ""; } catch { /* тело не json */ }
  return "HTTP " + res.status + (detail ? ": " + detail : "");
}

async function streamChat(text, bodyEl) {
  state.abortController = new AbortController();
  const res = await fetch("/api/chat/stream", {
    method: "POST",
    headers: {"content-type": "application/json"},
    body: JSON.stringify({session_id: state.sid, message: text, model: state.model}),
    signal: state.abortController.signal,
  });
  if (!res.ok) throw new Error(await httpError(res));
  state.connected = true;

  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  let acc = "";
  let finished = false;

  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      let idx;
      while ((idx = buf.indexOf("\n\n")) !== -1) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        for (const line of block.split("\n")) {
          if (!line.startsWith("data:")) continue;
          const raw = line.slice(5).trim();
          if (!raw) continue;
          let ev;
          try {
            ev = JSON.parse(raw);
          } catch {
            continue;
          }
          if (ev.error) {
            bodyEl.textContent = (bodyEl.textContent || "") + "\n[ошибка: " + ev.error + "]";
          }
          if (typeof ev.text === "string") {
            acc += ev.text;
            bodyEl.dataset.raw = acc;
            bodyEl.innerHTML = linkSources(acc) + '<span class="cursor">▌</span>';
            scrollToBottomIfNeeded($("#messages"));
          }
          if (ev.done) {
            finished = true;
            if (!ev.error) {
              setBody(bodyEl, acc);
              noteCutoff(bodyEl, ev.stop_reason);
              setModelName(bodyEl, ev.model);
              applyUsage(ev);
            }
          }
        }
      }
    }
  } catch (e) {
    if (e.name === "AbortError") {
      setBody(bodyEl, acc ? acc + " [остановлено]" : "[остановлено]");
      finished = true;
    } else {
      bodyEl.textContent = acc + "\n[обрыв связи: " + e.message + "]";
      state.connected = false;
      throw e;
    }
  } finally {
    if (!finished) setBody(bodyEl, acc || "");
    state.abortController = null;
  }
}

async function plainChat(text, bodyEl) {
  state.abortController = new AbortController();
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: {"content-type": "application/json"},
    body: JSON.stringify({session_id: state.sid, message: text, model: state.model}),
    signal: state.abortController.signal,
  });
  let data = {};
  try { data = await res.json(); } catch { /* тело не json */ }
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  if (data.error) { bodyEl.textContent = "ошибка: " + data.error; return; }
  setBody(bodyEl, data.text || "");
  noteCutoff(bodyEl, data.stop_reason);
  setModelName(bodyEl, data.model);
  applyUsage(data);
}
// ---------- escalate ----------
function setModelName(bodyEl, model) {
  const name = bodyEl.parentElement && bodyEl.parentElement.querySelector(".model-name");
  if (name && model) name.textContent = model;
}

function wireEscalate() {
  const btn = $("#escalate");
  if (!btn) return;
  btn.onclick = async () => {
    if (state.streaming) return;
    const msgs = document.querySelectorAll("#messages .msg.assistant .body");
    const last = msgs[msgs.length - 1];
    if (!last || !state.sid) return;
    // both blocks, so a failed rewrite puts the whole answer back
    const prevFull = last.dataset.rawFull || last.dataset.raw || "";
    btn.disabled = true;
    last.innerHTML = '<span class="spinner">⠋</span> думаю...';
    try {
      const r = await fetch("/api/escalate", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ session_id: state.sid }),
      }).then((r) => r.json());
      if (r.error) { setBody(last, prevFull); noteError(last, "ошибка: " + r.error); return; }
      setBody(last, r.text || "");
      noteCutoff(last, r.stop_reason);
      setModelName(last, r.model);
      applyUsage(r);
    } catch (e) {
      setBody(last, prevFull);
      noteError(last, "нет связи с сервером");
    } finally {
      btn.disabled = false;
    }
  };
}

// ---------- new session btn ----------
function wireNewSession() {
  const b = $("#new-session");
  if (b) b.onclick = newSession;
}

// ---------- status line ----------
function renderStatus(o) {
  if (o.base_tokens != null) state.base_tokens = o.base_tokens;
  if (o.base_loaded != null) state.baseLoaded = o.base_loaded;
  if (o.cost != null) state.lastCost = o.cost;

  const bt = state.base_tokens;
  const base = bt == null ? "○" : "●";
  const baseK = bt == null ? "?" : (bt / 1000).toFixed(1) + "k";
  const cacheDot = state.cacheHit ? "●" : "○";
  // $? — the model has no price in the settings, so the sum is unknown
  const cost = state.costKnown ? "$" + Number(state.lastCost || 0).toFixed(4) : "$?";
  const t = state.startedAt ? fmtDur(Date.now() - state.startedAt) : "0:00";
  const sid = state.sid || "----";
  // the day's sum is tiny after the first cheap answer: one more digit until it reaches a cent
  const spentNum = Number(state.spentToday) || 0;
  const spent = spentNum ? ` · today $${spentNum < 0.01 ? spentNum.toFixed(4) : spentNum.toFixed(3)}` : "";
  const stubMark = state.stub ? " · демо" : "";
  let ctx = "";
  if (state.ctxTokens) {
    const limit = state.contextLimit || 1000000;
    const pct = Math.round((state.ctxTokens / limit) * 100);
    ctx = ` · ctx ${state.ctxTokens} (${pct}%)`;
    if (pct >= 80) ctx += " ⚠";
  }
  $("#status-text").textContent =
      `${state.model || "модель не задана"} · ${sid} · ${base} база ${baseK} · ${cacheDot} кэш · ${cost}${spent}${ctx} · ${t}${stubMark}`;
  const statusEl = $("#status");
  statusEl.classList.toggle("warn", state.ctxTokens > (state.contextLimit || 1000000) * 0.8);
  statusEl.classList.toggle("error", !state.connected);
  statusEl.classList.toggle("connected", state.connected);
}

function fmtDur(ms) {
  const s = Math.floor(ms / 1000);
  const m = Math.floor(s / 60);
  return m + ":" + String(s % 60).padStart(2, "0");
}

function scrollToBottomIfNeeded(el) {
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  if (nearBottom) el.scrollTop = el.scrollHeight;
}

// tick the clock
setInterval(() => { if (state.startedAt && state.sid) renderStatus({ base_tokens: null, base_loaded: null }); }, 1000);

// ---------- settings ----------
let settingsPrevTtl = null;
let savedKey = { has: false, hint: "" };

function providerPreset() {
  return PROVIDER_PRESETS.find((p) => p.id === $("#set-provider").value) || PROVIDER_PRESETS[0];
}

// this machine or the local network: such a provider needs no key
function isLocalUrl(url) {
  let h;
  try { h = new URL(url).hostname; } catch { return false; }
  return h === "localhost" || h === "[::1]" || h === "::1"
      || /^127\./.test(h) || /^10\./.test(h) || /^192\.168\./.test(h)
      || /^172\.(1[6-9]|2\d|3[01])\./.test(h);
}

function updateKeyHints() {
  const input = $("#set-api-key");
  const local = !$("#set-base-url").value.trim()
    ? providerPreset().id === "ollama"
    : isLocalUrl($("#set-base-url").value.trim());
  input.placeholder = savedKey.has ? "сохранён" + (savedKey.hint ? " ····" + savedKey.hint : "")
                    : local ? "не нужен для локального провайдера"
                    : "не задан";
  $("#api-key-hint").textContent = savedKey.has
    ? "оставьте пустым, чтобы не менять ключ. Ключ привязан к адресу API: при переходе на другой адрес введите ключ заново"
    : "";
}

function fillProviderForm(p) {
  savedKey = { has: !!p.has_key, hint: p.key_hint || "" };
  const preset = PROVIDER_PRESETS.find((x) => x.type === p.type && x.base_url === p.base_url)
              || PROVIDER_PRESETS.find((x) => x.id === "custom-" + p.type)
              || PROVIDER_PRESETS[0];
  $("#set-provider").value = preset.id;
  showTtlRow(preset.type);
  $("#set-base-url").value = p.base_url || "";
  $("#set-api-key").value = "";
  $("#set-model").value = p.model || "";
  $("#set-model-escalate").value = p.model_escalate || "";
  const prices = p.prices || {};
  $("#set-price-in").value = prices.in ?? "";
  $("#set-price-out").value = prices.out ?? "";
  $("#set-price-esc-in").value = prices.escalate_in ?? "";
  $("#set-price-esc-out").value = prices.escalate_out ?? "";
  $("#settings-test-result").textContent = "";
  $("#settings-test-result").className = "hint";
  $("#settings-error").textContent = "";
  updateKeyHints();
}

function providerFromForm() {
  const num = (id) => {
    const v = $(id).value.trim();
    const n = v === "" ? null : Number(v);
    return Number.isFinite(n) ? n : null;
  };
  const model = $("#set-model").value.trim();
  const escalate = $("#set-model-escalate").value.trim();
  const p = {
    type: providerPreset().type,
    base_url: $("#set-base-url").value.trim(),
    api_key: $("#set-api-key").value.trim(),
    model,
    model_escalate: escalate,
    prices: { in: num("#set-price-in"), out: num("#set-price-out") },
  };
  // one price per model: the second pair is dropped when both fields name the same model
  if (model !== escalate) {
    p.prices.escalate_in = num("#set-price-esc-in");
    p.prices.escalate_out = num("#set-price-esc-out");
  }
  return p;
}

async function wireSettings() {
  const modal = $("#settings-modal");
  const ttl = $("#set-ttl");
  const ttlHint = $("#ttl-hint");
  const stream = $("#set-stream");
  const save = $("#settings-save");
  const err = $("#settings-error");
  const test = $("#settings-test");
  const testResult = $("#settings-test-result");

  const sel = $("#set-provider");
  for (const p of PROVIDER_PRESETS) sel.appendChild(new Option(p.label, p.id));
  // a preset replaces the address; a key typed for the previous one is not carried over
  sel.onchange = () => {
    $("#set-base-url").value = providerPreset().base_url;
    $("#set-api-key").value = "";
    testResult.textContent = "";
    showTtlRow(providerPreset().type);
    updateKeyHints();
  };
  $("#set-base-url").addEventListener("input", updateKeyHints);
  $("#set-api-key").addEventListener("input", updateKeyHints);
  // prices belong to a model name: a renamed model starts without them
  $("#set-model").addEventListener("input", () => { $("#set-price-in").value = ""; $("#set-price-out").value = ""; });
  $("#set-model-escalate").addEventListener("input", () => { $("#set-price-esc-in").value = ""; $("#set-price-esc-out").value = ""; });

  const ttlHintText = (changed) => changed
    ? "смена TTL сбросит текущий кэш — следующий запрос будет дороже"
    : "кэш держится, пока текст регламентов не меняется";
  const showTtlHint = () => {
    const changed = ttl.value !== settingsPrevTtl;
    ttlHint.classList.toggle("warn", changed);
    ttlHint.textContent = ttlHintText(changed);
  };

  const fillForm = async () => {
    const st = await fetch("/api/settings").then((r) => r.json());
    ttl.value = st.cache_ttl;
    stream.checked = !!st.stream_default;
    settingsPrevTtl = st.cache_ttl;
    showTtlHint();
    fillProviderForm(st.provider || {});
  };
  await fillForm();

  $("#settings-btn").onclick = () => {
    // every opening starts from what is saved now
    fillForm().catch((e) => { err.textContent = e.message; });
    modal.classList.remove("hidden");
  };
  $("#settings-close").onclick = () => modal.classList.add("hidden");
  modal.onclick = (e) => { if (e.target === modal) modal.classList.add("hidden"); };

  // a short request with the fields as they are now, saved or not
  test.onclick = async () => {
    test.disabled = true;
    testResult.className = "hint";
    testResult.textContent = "проверяю...";
    try {
      const r = await fetch("/api/settings/test", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ provider: providerFromForm() }),
      }).then((r) => r.json());
      if (r.ok) {
        testResult.className = "hint ok";
        testResult.textContent = "связь ок · " + (r.latency_ms / 1000).toFixed(2).replace(".", ",") + " с";
      } else {
        testResult.className = "hint fail";
        testResult.textContent = String(r.detail || r.error || "нет связи").slice(0, 200);
      }
    } catch (e) {
      testResult.className = "hint fail";
      testResult.textContent = e.message;
    } finally {
      test.disabled = false;
    }
  };

  ttl.onchange = showTtlHint;

  save.onclick = async () => {
    save.disabled = true;
    err.textContent = "";
    try {
      const r = await fetch("/api/settings", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          cache_ttl: ttl.value, stream_default: stream.checked,
          provider: providerFromForm(),
        }),
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok) {
        settingsPrevTtl = data.cache_ttl;
        state.stream = !!data.stream_default;
        state.cacheHit = false;
        const st = await fetch("/api/status").then((x) => x.json());
        applyRemoteStatus(st);
        renderStatus({});
        modal.classList.add("hidden");
      } else {
        err.textContent = data.detail || data.error || ("HTTP " + r.status);
      }
    } catch (e) {
      err.textContent = e.message;
    } finally {
      save.disabled = false;
    }
  };
}

// ---------- search ----------
async function wireSearch() {
  const inp = $("#session-search");
  if (!inp) return;
  let timer = null;
  inp.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => reloadSessions(), 200);
  };
}

function escapeHtml(s) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function linkSources(text) {
  const safe = escapeHtml(text || "");
  return safe.replace(/\[SOURCE:\s*([^\]]+)\]/g, (match, filename) => {
    const name = filename.trim().replace(/"/g, "&quot;");
    return `<a href="#" class="source-link" data-file="${name}">[${name}]</a>`;
  });
}

function splitKoraAnswer(fullText) {
  const t = fullText || "";
  const draftMatch = t.match(/\[ЧЕРНОВИК КЛИЕНТУ\]\s*([\s\S]*?)(?=\n*\[НУЖНО ПРОВЕРИТЬ В CRM\]|$)/);
  const checkMatch = t.match(/\[НУЖНО ПРОВЕРИТЬ В CRM\]\s*([\s\S]*)/);
  if (!draftMatch && !checkMatch) return { draft: t, checks: null };
  return {
    draft:  draftMatch ? draftMatch[1].trim() : "",
    checks: checkMatch ? checkMatch[1].trim() : null,
  };
}

function setBody(bodyEl, text) {
  const full = text || "";
  const { draft, checks } = splitKoraAnswer(full);

  bodyEl.dataset.raw = draft;
  bodyEl.dataset.rawFull = full;
  bodyEl.innerHTML = linkSources(draft);

  const wrap = bodyEl.parentElement;
  if (!wrap) return;

  wrap.querySelectorAll(".check-block, .expand-btn, .cut-note, .copy-note").forEach(n => n.remove());

  if (checks) {
    const cb = el("div", "check-block");
    cb.innerHTML =
      '<div class="check-header">⚠ ПРОВЕРИТЬ В CRM ПЕРЕД ОТПРАВКОЙ</div>' +
      '<div class="check-body">' + linkSources(checks) + '</div>';
    wrap.insertBefore(cb, bodyEl.nextSibling);
  }

  // fields the operator still has to fill in before the draft goes out
  const fields = placeholdersOf(draft);
  if (fields.length) {
    wrap.appendChild(el("div", "copy-note", "не заполнено: " + fields.join(", ")));
  }

  bodyEl.classList.remove("collapsed");
  if (draft.split("\n").length > 10) {
    bodyEl.classList.add("collapsed");
    const toggle = el("button", "expand-btn", "показать полностью");
    toggle.onclick = () => {
      const isCollapsed = bodyEl.classList.toggle("collapsed");
      toggle.textContent = isCollapsed ? "показать полностью" : "свернуть";
    };
    wrap.appendChild(toggle);
  }
}

function noteCutoff(bodyEl, reason) {
  if (reason !== "max_tokens" || !bodyEl.parentElement) return;
  const n = el("div", "cut-note", "ответ обрезан по лимиту токенов");
  bodyEl.parentElement.appendChild(n);
}

function noteError(bodyEl, text) {
  if (!bodyEl.parentElement) return;
  bodyEl.parentElement.appendChild(el("div", "cut-note err", text));
}

function applyUsage(ev) {
  if (!ev) return;
  state.cacheHit = !!ev.cache_hit;
  if (ev.stub != null) state.stub = !!ev.stub;
  // the demo answer costs nothing, whatever model name it was given
  state.costKnown = !!ev.stub || ev.cost_known !== false;
  const prompt = (ev.tin || 0) + (ev.cache_read || 0) + (ev.cache_write || 0);
  if (prompt) state.ctxTokens = prompt;
  if (ev.cost) state.spentToday = (state.spentToday || 0) + Number(ev.cost);
  renderStatus({
    base_tokens: ev.base_tokens, base_loaded: ev.base_loaded,
    cost: ev.cost || 0, tin: ev.tin || 0, tout: ev.tout || 0,
  });
}

// ---------- model select ----------
function wireModelSelect() {
  const sel = $("#model-select");
  if (!sel) return;
  sel.onchange = () => {
    state.model = sel.value;
    renderStatus({});
  };
}

async function checkConnection() {
  try {
    const res = await fetch("/api/status");
    if (res.status === 401) { window.location.href = "/login"; return; }
    if (!res.ok) throw new Error("status " + res.status);
    const st = await res.json();
    state.connected = true;
    state.spentToday = st.spent_today || 0;
    if (typeof st.stream_default === "boolean") state.stream = st.stream_default;
    applyRemoteStatus(st);
  } catch (e) {
    state.connected = false;
  }
  renderStatus({});
}

// ---------- templates ----------
const TPL_KEY = "kora_templates";
const TPL_SEED = "kora_templates_seeded_v1";

function tplText(t)  { return typeof t === "string" ? t : (t.text || ""); }
function tplLabel(t) {
  if (typeof t === "string") return t.slice(0, 40) + (t.length > 40 ? "…" : "");
  const code = t.code ? `[${t.code}] ` : "";
  return code + (t.title || tplText(t).slice(0, 40));
}

function saveTemplates() {
  localStorage.setItem(TPL_KEY, JSON.stringify(state.templates));
  renderTemplates();
}

function insertTemplate(text) {
  const input = $("#input");
  const start = input.selectionStart ?? input.value.length;
  const end   = input.selectionEnd ?? start;
  // the operator's name is known, so the template gets it right away
  const filled = text.replace(/\{\{имя_администратора\}\}/g, state.operatorName || "{{имя_администратора}}");
  input.value = input.value.slice(0, start) + filled + input.value.slice(end);
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 160) + "px";
  input.focus();
  const m = input.value.match(/\{\{[^}]+\}\}/);
  if (m) {
    const i = input.value.indexOf(m[0]);
    input.setSelectionRange(i, i + m[0].length);
  }
}

function renderTemplates() {
  const list = $("#templates-list");
  if (!list) return;
  list.innerHTML = "";
  const q = (($("#tpl-search") && $("#tpl-search").value) || "").toLowerCase();
  state.templates
    .map((t, idx) => ({ t, idx }))
    .filter(({ t }) => !q
      || tplText(t).toLowerCase().includes(q)
      || tplLabel(t).toLowerCase().includes(q))
    .forEach(({ t, idx }) => {
      const chip = el("div", "template-chip");
      chip.appendChild(el("span", "template-text", tplLabel(t)));
      chip.onclick = (e) => {
        if (e.target.classList.contains("del")) return;
        insertTemplate(tplText(t));
      };
      const del = el("span", "del", "×");
      del.onclick = (e) => {
        e.stopPropagation();
        state.templates.splice(idx, 1);
        saveTemplates();
      };
      chip.appendChild(del);
      list.appendChild(chip);
    });
}

function wireTemplates() {
  const btn     = $("#templates-btn");
  const panel   = $("#templates-panel");
  const saveBtn = $("#templates-save-current");
  if (!btn || !panel) return;

  btn.onclick = () => panel.classList.toggle("hidden");

  saveBtn.onclick = () => {
    const text = $("#input").value.trim();
    if (!text) return;
    if (state.templates.some(t => tplText(t) === text)) return;
    state.templates.push({ id: "user_" + Date.now(), code: "USR", title: "Мой шаблон", text });
    saveTemplates();
  };

  const search = $("#tpl-search");
  if (search) search.addEventListener("input", renderTemplates);

  renderTemplates();
}

// ---------- docs ----------
async function wireDocs() {
  const modal = $("#docs-modal");
  const close = $("#docs-close");
  const btn = $("#docs-btn");
  if (!modal || !close || !btn) return;

  btn.onclick = async () => {
    const body = modal.querySelector(".modal-body");
    body.textContent = "загрузка...";
    modal.classList.remove("hidden");
    try {
      const r = await fetch("/api/docs").then(res => res.json());
      body.textContent = r.text || "регламентов нет";
    } catch (e) {
      body.textContent = "ошибка: " + e.message;
    }
  };

  close.onclick = () => modal.classList.add("hidden");
  modal.onclick = (e) => { if (e.target === modal) modal.classList.add("hidden"); };
    // Делегирование кликов по ссылкам на источники
  $("#messages").addEventListener("click", async (e) => {
    if (e.target && e.target.classList.contains("source-link")) {
      e.preventDefault();
      const filename = e.target.getAttribute("data-file");
      const body = modal.querySelector(".modal-body");
      body.textContent = "загрузка...";
      modal.classList.remove("hidden");
      try {
        const r = await fetch("/api/docs").then(res => res.json());
        // Ищем нужный файл в тексте (он там разделен === filename ===)
        const parts = r.text.split("=== ");
        const targetPart = parts.find(p => p.startsWith(filename));
        body.textContent = targetPart ? "=== " + targetPart : "Файл не найден";
      } catch (err) {
        body.textContent = "ошибка: " + err.message;
      }
    }
  });
}

boot().catch((e) => {
  document.body.innerHTML = "<pre style='color:#f66;padding:24px'>boot: " + e + "</pre>";
});
