# language: Python, file: kora/db.py
# sqlite schema: sessions, messages, documents, request_log
import sqlite3, time
from . import config
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  name TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  model TEXT,
  cache_hit INTEGER,
  cost_usd REAL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL,
  content TEXT NOT NULL,
  tokens INTEGER NOT NULL,
  loaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  model TEXT,
  status TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_hit INTEGER,
  cost_usd REAL,
  ts TEXT NOT NULL
);
"""

@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        yield c
        c.commit()
    finally:
        c.close()

def init():
    with conn() as c:
        c.executescript(SCHEMA)

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def create_session(sid: str):
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO sessions(id, created_at, updated_at) VALUES(?,?,?)",
                  (sid, now(), now()))

def session_exists(sid: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is not None

TITLE_MAX = 40

def _title_from(content: str) -> str:
    """First non-empty line of a message, cut to sidebar width."""
    line = next((l.strip() for l in content.splitlines() if l.strip()), "")
    return line[:TITLE_MAX] + ("…" if len(line) > TITLE_MAX else "")

def list_sessions():
    with conn() as c:
        rows = c.execute("""
            SELECT s.id, s.name, s.created_at, s.updated_at,
                   (SELECT content FROM messages WHERE session_id = s.id ORDER BY id DESC LIMIT 1) as last_msg
            FROM sessions s
            ORDER BY s.updated_at DESC
        """).fetchall()
        return [dict(r) for r in rows]

def touch_session(sid: str):
    with conn() as c:
        c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now(), sid))

def add_user_turn(sid, content, reuse_if_same=False):
    """Insert a user message. Reuse an unanswered duplicate, or any same last user text."""
    with conn() as c:
        if reuse_if_same:
            row = c.execute(
                "SELECT content FROM messages WHERE session_id=? AND role='user' ORDER BY id DESC LIMIT 1",
                (sid,)).fetchone()
            if row and row["content"] == content:
                return
        else:
            row = c.execute(
                "SELECT role, content FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1",
                (sid,)).fetchone()
            if row and row["role"] == "user" and row["content"] == content:
                return
        unnamed = c.execute("""SELECT name FROM sessions s WHERE s.id=?
                               AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id=s.id)""",
                            (sid,)).fetchone()
        c.execute("""INSERT INTO messages(session_id, role, content, model, cache_hit, cost_usd, created_at)
                     VALUES(?,?,?,?,?,?,?)""",
                  (sid, "user", content, None, None, None, now()))
        if unnamed and not unnamed["name"]:
            # a dialog is titled by its first message until the operator renames it
            c.execute("UPDATE sessions SET name=? WHERE id=?", (_title_from(content), sid))
        c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now(), sid))

def delete_trailing_user_message(sid):
    """Drop the last row when an aborted request produced no assistant text."""
    with conn() as c:
        row = c.execute(
            "SELECT id, role FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (sid,)).fetchone()
        if row and row["role"] == "user":
            c.execute("DELETE FROM messages WHERE id=?", (row["id"],))

def add_message(sid, role, content, model=None, cache_hit=None, cost_usd=None):
    with conn() as c:
        c.execute("""INSERT INTO messages(session_id, role, content, model, cache_hit, cost_usd, created_at)
                     VALUES(?,?,?,?,?,?,?)""",
                  (sid, role, content, model, cache_hit, cost_usd, now()))
        c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now(), sid))

def get_messages(sid):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT role, content, model FROM messages WHERE session_id=? ORDER BY id ASC", (sid,))]

def replace_last_assistant(sid, content, model, cache_hit, cost_usd):
    with conn() as c:
        row = c.execute("SELECT id FROM messages WHERE session_id=? AND role='assistant' ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        if row:
            c.execute("UPDATE messages SET content=?, model=?, cache_hit=?, cost_usd=? WHERE id=?",
                      (content, model, cache_hit, cost_usd, row["id"]))
            c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now(), sid))

def log_request(sid, model, status, tin, tout, cache_hit, cost):
    with conn() as c:
        c.execute("""INSERT INTO request_log(session_id, model, status, input_tokens, output_tokens, cache_hit, cost_usd, ts)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (sid, model, status, tin, tout, cache_hit, cost, now()))

def local_midnight_utc_iso():
    """Start of the machine's local day, written as the same UTC stamp used in request_log."""
    lt = time.localtime()
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(midnight))

def total_cost_today():
    with conn() as c:
        row = c.execute(
            "SELECT SUM(cost_usd) as total FROM request_log WHERE ts >= ?",
            (local_midnight_utc_iso(),)).fetchone()
        return row["total"] or 0.0

def search_sessions(q: str):
    """Match session name, id, or any message. Case-fold in Python so Cyrillic works."""
    needle = q.casefold()
    sessions = list_sessions()
    if not needle:
        return sessions
    with conn() as c:
        rows = c.execute("SELECT session_id, content FROM messages").fetchall()
    hit = set()
    for s in sessions:
        blob = f"{s.get('name') or ''} {s['id']}"
        if needle in blob.casefold():
            hit.add(s["id"])
    for r in rows:
        if needle in (r["content"] or "").casefold():
            hit.add(r["session_id"])
    return [s for s in sessions if s["id"] in hit]

def delete_session(sid: str):
    with conn() as c:
        c.execute("DELETE FROM messages WHERE session_id=?", (sid,))
        c.execute("DELETE FROM sessions WHERE id=?", (sid,))

def rename_session(sid: str, name: str):
    with conn() as c:
        c.execute("UPDATE sessions SET name=? WHERE id=?", (name, sid))