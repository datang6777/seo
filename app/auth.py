from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional

from .db import connect, now_iso

SESSION_COOKIE = "seo_session"
SESSION_DAYS = 7
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (SCRYPT_N, SCRYPT_R, SCRYPT_P, salt.hex(), dk.hex())


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_hex = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = (datetime.now().astimezone() + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    with connect() as conn:
        conn.execute(
            "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (_token_hash(token), user_id, now_iso(), expires),
        )
    return token


def delete_session(token: Optional[str]) -> None:
    if not token:
        return
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def user_for_token(token: Optional[str]) -> Optional[dict[str, Any]]:
    if not token:
        return None
    with connect() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, u.is_internal, s.expires_at
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (_token_hash(token),),
        ).fetchone()
    if not row:
        return None
    try:
        if datetime.fromisoformat(row["expires_at"]) < datetime.now().astimezone():
            delete_session(token)
            return None
    except ValueError:
        return None
    return {"id": row["id"], "username": row["username"], "is_internal": bool(row["is_internal"])}


def current_user(request) -> Optional[dict[str, Any]]:
    return user_for_token(request.cookies.get(SESSION_COOKIE))


def can_view_task(user: Optional[dict[str, Any]], task: dict[str, Any], site: Optional[dict[str, Any]] = None) -> bool:
    """任务/报告可见规则：
    - 手动任务：只有提交人本人可见。
    - 定时巡检：归到站点，只有站点登记人可见。
    - 没有归属的旧数据、没有登记人的站点的巡检：只有内部账号可见。
    未登录一律不可见。
    """
    if not user:
        return False
    if user.get("is_internal"):
        return True  # 内部账号为管理员，可查看全部任务/报告
    owner = task.get("owner_user_id")
    if owner:
        return owner == user["id"]
    if task.get("source") == "scheduled":
        site_owner = (site or {}).get("owner_user_id")
        if site_owner:
            return site_owner == user["id"]
    return bool(user.get("is_internal"))
