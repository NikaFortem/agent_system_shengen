import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Optional

SESSION_TTL_S = 7 * 24 * 3600


@dataclass
class Pending:
    action_id: str
    tool: str
    args: dict
    card: dict
    expires_at: float


@dataclass
class SessionState:
    session_id: str
    user_id: str
    status: str = "idle"
    messages: list = field(default_factory=list)
    step: int = 0
    pending: Optional[dict] = None
    done_keys: list = field(default_factory=list)
    idem: dict = field(default_factory=dict)
    files: dict = field(default_factory=dict)      # action_id → путь к .ics (отдаёт GET …/calendar/{action_id}.ics)
    version: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self._init()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _init(self):
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS sessions "
                      "(session_id TEXT PRIMARY KEY, user_id TEXT, version INTEGER, data TEXT)")

    def create(self, session_id, user_id):
        st = SessionState(session_id=session_id, user_id=user_id)
        with self._conn() as c:
            c.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                      (session_id, user_id, st.version, json.dumps(asdict(st), ensure_ascii=False, default=str)))
        return st

    def purge_expired(self):
        """Срок хранения: сессии старше SESSION_TTL_S удаляются из базы, а не только перестают открываться."""
        now, gone = time.time(), []
        with self._conn() as c:
            for row in c.execute("SELECT session_id, data FROM sessions").fetchall():
                if now - json.loads(row["data"]).get("created_at", now) > SESSION_TTL_S:
                    gone.append(row["session_id"])
            c.executemany("DELETE FROM sessions WHERE session_id=?", [(s,) for s in gone])
        return gone

    def load(self, session_id):
        with self._conn() as c:
            row = c.execute("SELECT data FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        if not row:
            return None
        data = json.loads(row["data"])
        known = SessionState.__dataclass_fields__
        st = SessionState(**{k: v for k, v in data.items() if k in known})
        if time.time() - st.created_at > SESSION_TTL_S:
            return None
        return st

    def save(self, st, expected_version):
        st.updated_at = time.time()
        st.version = expected_version + 1
        payload = json.dumps(asdict(st), ensure_ascii=False, default=str)
        with self._conn() as c:
            cur = c.execute("UPDATE sessions SET version=?, data=?, user_id=? WHERE session_id=? AND version=?",
                            (st.version, payload, st.user_id, st.session_id, expected_version))
            if cur.rowcount == 0:
                raise ConflictError(st.session_id)
        return st


class ConflictError(Exception):
    pass
