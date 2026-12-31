from __future__ import annotations

from contextlib import closing
from datetime import datetime
import re
import sqlite3
import urllib.parse
from typing import Dict, List

from .config import (
    ALLOWED_SETTING_KEYS,
    DB_PATH,
    DEFAULT_SETTINGS,
    IST_TZ,
    MONGODB_DB,
    MONGODB_URI,
)
from .logging_cfg import get_logger

logger = get_logger(__name__)

db_backend: str = "sqlite"
mongo_client = None
mongo_db = None
_initialized: bool = False


def _now_ist() -> datetime:
    return datetime.now(IST_TZ)


def get_backend() -> str:
    return db_backend


def _connect_sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _mongo_next_seq(name: str) -> int:
    from pymongo import ReturnDocument

    doc = mongo_db["counters"].find_one_and_update(
        {"_id": name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["seq"])


def _encode_uri_component(value: str) -> str:
    """Percent-encode raw credentials losslessly without double-encoding valid URL-encoded strings."""
    raw_special = set("@:/?#[]!$&'()*+,;= ")
    has_raw_special = any(ch in raw_special for ch in value)
    if has_raw_special or not re.search(r"%[0-9A-Fa-f]{2}", value):
        return urllib.parse.quote_plus(value)
    return value


def _escape_mongo_uri(uri: str) -> str:
    """RFC 3986 percent-encode user/password in MongoDB URIs safely."""
    m = re.match(r"^(mongodb(?:\+srv)?://)([^/]+)(.*)$", uri.strip())
    if not m:
        return uri
    scheme, authority, rest = m.groups()
    if "@" not in authority:
        return uri
    userinfo, host = authority.rsplit("@", 1)
    if ":" not in userinfo:
        return uri
    user, pwd = userinfo.split(":", 1)
    return f"{scheme}{_encode_uri_component(user)}:{_encode_uri_component(pwd)}@{host}{rest}"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def init_db() -> None:
    global db_backend, mongo_client, mongo_db, _initialized
    with closing(_connect_sqlite()) as conn:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT,
                    content TEXT,
                    timestamp TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact TEXT UNIQUE,
                    created_at TEXT
                )
                """
            )
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
                )

    if MONGODB_URI:
        try:
            from pymongo import MongoClient

            safe_uri = _escape_mongo_uri(MONGODB_URI)
            client = MongoClient(
                safe_uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=5000,
            )
            client.admin.command("ping")
            mongo_client = client
            mongo_db = client[MONGODB_DB]
            for k, v in DEFAULT_SETTINGS.items():
                mongo_db["settings"].update_one(
                    {"_id": k}, {"$setOnInsert": {"value": v}}, upsert=True
                )
            mongo_db["messages"].create_index("seq")
            mongo_db["memories"].create_index("id", unique=True)
            mongo_db["memories"].create_index("fact", unique=True)
            db_backend = "mongodb"
            logger.info("Connected to MongoDB Atlas (%s)", MONGODB_DB)
        except Exception as e:
            mongo_client = None
            mongo_db = None
            db_backend = "sqlite"
            logger.warning("MongoDB connection failed (%s), falling back to SQLite.", e)
    else:
        db_backend = "sqlite"
        logger.info("MONGODB_URI not set; using local SQLite (WAL mode).")
    _initialized = True


def ensure_db_initialized() -> None:
    if not _initialized:
        init_db()


def close_db() -> None:
    global mongo_client, mongo_db, db_backend, _initialized
    if mongo_client is not None:
        try:
            mongo_client.close()
        except Exception:
            pass
    mongo_client = None
    mongo_db = None
    _initialized = False


def get_settings() -> Dict[str, str]:
    ensure_db_initialized()
    out = dict(DEFAULT_SETTINGS)
    if db_backend == "mongodb" and mongo_db is not None:
        for doc in mongo_db["settings"].find({}):
            out[str(doc["_id"])] = str(doc.get("value", ""))
        return out
    with closing(_connect_sqlite()) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    for k, v in rows:
        out[str(k)] = str(v)
    return out


def get_volume_int(settings: Dict[str, str] | None = None) -> int:
    """Safely parse persisted speaker volume clamped to 0..100."""
    s = settings if settings is not None else get_settings()
    try:
        return max(0, min(100, int(float(str(s.get("volume", "80")).strip()))))
    except (TypeError, ValueError):
        return 80


def save_settings(data: dict) -> None:
    ensure_db_initialized()
    filtered = {k: str(v) for k, v in data.items() if k in ALLOWED_SETTING_KEYS and v is not None}
    if not filtered:
        return
    if db_backend == "mongodb" and mongo_db is not None:
        for k, v in filtered.items():
            mongo_db["settings"].update_one(
                {"_id": k}, {"$set": {"value": v}}, upsert=True
            )
        return
    with closing(_connect_sqlite()) as conn:
        with conn:
            for k, v in filtered.items():
                conn.execute("REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))


def add_message(role: str, content: str) -> None:
    ensure_db_initialized()
    now = _now_ist()
    ts = now.strftime("%d-%m %H:%M:%S")
    if db_backend == "mongodb" and mongo_db is not None:
        seq = _mongo_next_seq("messages")
        mongo_db["messages"].insert_one(
            {
                "seq": seq,
                "role": role,
                "content": content,
                "timestamp": ts,
                "created_at": now.isoformat(),
            }
        )
        return
    with closing(_connect_sqlite()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
                (role, content, ts),
            )


def get_history(limit: int = 12) -> List[dict]:
    ensure_db_initialized()
    if db_backend == "mongodb" and mongo_db is not None:
        rows = list(
            mongo_db["messages"]
            .find({}, {"_id": 0, "role": 1, "content": 1, "timestamp": 1})
            .sort("seq", -1)
            .limit(limit)
        )
        rows.reverse()
        return [
            {
                "role": r.get("role", ""),
                "content": r.get("content", ""),
                "timestamp": r.get("timestamp", ""),
            }
            for r in rows
        ]
    with closing(_connect_sqlite()) as conn:
        rows = conn.execute(
            "SELECT role, content, timestamp FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"role": r[0], "content": r[1], "timestamp": r[2]} for r in reversed(rows)]


def clear_history() -> None:
    ensure_db_initialized()
    if db_backend == "mongodb" and mongo_db is not None:
        mongo_db["messages"].delete_many({})
        return
    with closing(_connect_sqlite()) as conn:
        with conn:
            conn.execute("DELETE FROM messages")


def add_memory(fact: str) -> None:
    ensure_db_initialized()
    fact = fact.strip()
    if not fact:
        return
    ts = _now_ist().strftime("%d-%m-%Y %H:%M")
    if db_backend == "mongodb" and mongo_db is not None:
        existing = mongo_db["memories"].find_one({"fact": fact})
        if existing:
            mongo_db["memories"].update_one(
                {"_id": existing["_id"]}, {"$set": {"created_at": ts}}
            )
        else:
            mem_id = _mongo_next_seq("memories")
            mongo_db["memories"].insert_one(
                {"id": mem_id, "fact": fact, "created_at": ts}
            )
        return
    with closing(_connect_sqlite()) as conn:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO memories (fact, created_at) VALUES (?, ?)",
                (fact, ts),
            )


def get_memories(limit: int = 30) -> List[dict]:
    ensure_db_initialized()
    if db_backend == "mongodb" and mongo_db is not None:
        rows = list(
            mongo_db["memories"]
            .find({}, {"_id": 0, "id": 1, "fact": 1, "created_at": 1})
            .sort("id", -1)
            .limit(limit)
        )
        return [
            {
                "id": int(r.get("id", 0)),
                "fact": r.get("fact", ""),
                "created_at": r.get("created_at", ""),
            }
            for r in rows
        ]
    with closing(_connect_sqlite()) as conn:
        rows = conn.execute(
            "SELECT id, fact, created_at FROM memories ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"id": r[0], "fact": r[1], "created_at": r[2]} for r in rows]


def delete_memory(mem_id: int) -> None:
    ensure_db_initialized()
    if db_backend == "mongodb" and mongo_db is not None:
        mongo_db["memories"].delete_one({"id": int(mem_id)})
        return
    with closing(_connect_sqlite()) as conn:
        with conn:
            conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))


def forget_memory_matching(keyword: str) -> int:
    ensure_db_initialized()
    kw = keyword.strip().lower()
    if not kw:
        return 0
    if db_backend == "mongodb" and mongo_db is not None:
        res = mongo_db["memories"].delete_many(
            {"fact": {"$regex": re.escape(kw), "$options": "i"}}
        )
        return int(res.deleted_count)
    escaped = _escape_like(kw)
    with closing(_connect_sqlite()) as conn:
        with conn:
            cur = conn.execute(
                "DELETE FROM memories WHERE LOWER(fact) LIKE ? ESCAPE '\\'",
                (f"%{escaped}%",),
            )
            return cur.rowcount
