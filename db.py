"""
读写 openai-cpa 的 SQLite 数据库（只读），以及本地推送记录数据库（读写）。

设计原则：
  - openai-cpa 的 data.db 只读访问（immutable=1），避免 WAL 锁冲突
  - 推送记录写入本地 /app/data/pushed.db，不污染 openai-cpa 数据库
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import List, Dict, Optional

# 本地推送记录 DB 路径（容器内持久化目录）
_LOCAL_DB = os.environ.get("LOCAL_DB_PATH", "/app/data/pushed.db")


# ── openai-cpa DB（只读）─────────────────────────────────────────────────────

@contextmanager
def _ro_conn(db_path: str):
    """只读连接，immutable=1 跳过 WAL/shm 锁，兼容 Docker 跨平台挂载。"""
    conn = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# ── 本地推送记录 DB（读写）────────────────────────────────────────────────────

def _ensure_local_db():
    os.makedirs(os.path.dirname(_LOCAL_DB), exist_ok=True)
    conn = sqlite3.connect(_LOCAL_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pushed (
            account_id  INTEGER PRIMARY KEY,
            email       TEXT,
            pushed_at   TEXT
        )
    """)
    conn.commit()
    conn.close()


def _get_pushed_ids() -> set:
    _ensure_local_db()
    conn = sqlite3.connect(_LOCAL_DB)
    ids = {r[0] for r in conn.execute("SELECT account_id FROM pushed").fetchall()}
    conn.close()
    return ids


def _mark_pushed_local(account_id: int, email: str):
    _ensure_local_db()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(_LOCAL_DB)
    conn.execute(
        "INSERT OR REPLACE INTO pushed (account_id, email, pushed_at) VALUES (?, ?, ?)",
        (account_id, email, now),
    )
    conn.commit()
    conn.close()


# ── 解析 token_data ────────────────────────────────────────────────────────────

def _parse_token(token_data_str: Optional[str]) -> Optional[Dict]:
    if not token_data_str:
        return None
    try:
        d = json.loads(token_data_str)
        if d.get("access_token") and d.get("refresh_token"):
            return d
    except Exception:
        pass
    return None


# ── 查询接口 ──────────────────────────────────────────────────────────────────

def get_accounts_need_push(db_path: str) -> List[Dict]:
    """
    场景1：有有效 codex token 但从未推送到 sub2api 的账号（查本地记录排除）。
    """
    pushed_ids = _get_pushed_ids()
    results = []
    with _ro_conn(db_path) as conn:
        cur = conn.execute(
            "SELECT id, email, token_data, created_at FROM accounts WHERE is_active = 1"
        )
        for row in cur.fetchall():
            if row["id"] in pushed_ids:
                continue
            td = _parse_token(row["token_data"])
            if td:
                results.append({
                    "id":         row["id"],
                    "email":      row["email"],
                    "token_data": td,
                    "created_at": row["created_at"],
                    "mode":       "push",
                })
    return results


def get_accounts_need_token(db_path: str) -> List[Dict]:
    """
    场景2：注册成功但没有有效 token 的账号，需要重新登录。
    """
    pushed_ids = _get_pushed_ids()
    results = []
    with _ro_conn(db_path) as conn:
        cur = conn.execute(
            "SELECT id, email, password, token_data, created_at FROM accounts WHERE is_active = 1"
        )
        for row in cur.fetchall():
            if row["id"] in pushed_ids:
                continue
            if not _parse_token(row["token_data"]):
                results.append({
                    "id":         row["id"],
                    "email":      row["email"],
                    "password":   row["password"],
                    "created_at": row["created_at"],
                    "mode":       "login",
                })
    return results


def get_stats(db_path: str) -> Dict:
    pushed_ids = _get_pushed_ids()
    with _ro_conn(db_path) as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE is_active = 1"
        ).fetchone()[0]
        has_token = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE is_active = 1 "
            "AND json_extract(token_data, '$.access_token') IS NOT NULL "
            "AND json_extract(token_data, '$.access_token') != '' "
            "AND json_extract(token_data, '$.refresh_token') IS NOT NULL "
            "AND json_extract(token_data, '$.refresh_token') != ''"
        ).fetchone()[0]
    pushed = len(pushed_ids)
    return {
        "total":      total,
        "has_token":  has_token,
        "no_token":   total - has_token,
        "pushed":     pushed,
        "not_pushed": max(0, has_token - pushed),
    }


def mark_pushed(db_path: str, account_id: int, token_data: Dict) -> None:
    """推送成功后记录到本地 pushed.db，不写 openai-cpa 数据库。"""
    _mark_pushed_local(account_id, token_data.get("email", ""))
