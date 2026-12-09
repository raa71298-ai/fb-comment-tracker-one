import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence, TypedDict, cast

DB_NAME = os.getenv("DB_PATH", "tracker.db")


class CommentRecord(TypedDict):
    comment_id: str
    post_id: str
    user_id: str
    user_name: str
    comment_text: str
    matched_keyword: str
    public_reply_sent: int
    dm_sent: int
    status_note: str
    created_at: str


class ChatRecord(TypedDict):
    id: int
    sender_psid: str
    direction: str
    message_text: str
    created_at: str


class DashboardStats(TypedDict):
    total_comments: int
    dms_sent: int
    public_replies: int
    active_chats: int


class AutoReplyRule(TypedDict):
    id: int
    keywords: str
    reply_text: str
    enabled: int


class PagePost(TypedDict):
    post_id: str
    message: str
    created_at: str
    permalink_url: str
    selected: int


class ImportedComment(TypedDict):
    comment_id: str
    post_id: str
    user_id: str
    user_name: str
    comment_text: str


class PendingFacebookPageOption(TypedDict):
    page_id: str
    page_name: str


class PendingFacebookPage(PendingFacebookPageOption):
    access_token: str


def get_connection() -> sqlite3.Connection:
    Path(DB_NAME).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_connection()
    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            comment_id TEXT PRIMARY KEY,
            post_id TEXT,
            user_id TEXT,
            user_name TEXT,
            comment_text TEXT,
            matched_keyword TEXT,
            public_reply_sent INTEGER DEFAULT 0,
            dm_sent INTEGER DEFAULT 0,
            status_note TEXT,
            created_at TEXT
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_psid TEXT,
            direction TEXT,
            message_text TEXT,
            created_at TEXT,
            facebook_message_id TEXT
        )
    """)
    chat_message_columns = {
        row["name"] for row in c.execute("PRAGMA table_info(chat_messages)").fetchall()
    }
    if "facebook_message_id" not in chat_message_columns:
        c.execute("ALTER TABLE chat_messages ADD COLUMN facebook_message_id TEXT")
    c.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_messages_facebook_message_id
        ON chat_messages (facebook_message_id)
        WHERE facebook_message_id IS NOT NULL
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS messenger_users (
            sender_psid TEXT PRIMARY KEY
        )
    """)
    c.execute("""
        INSERT OR IGNORE INTO messenger_users (sender_psid)
        SELECT DISTINCT sender_psid
        FROM chat_messages
        WHERE direction = 'INCOMING'
            AND sender_psid IS NOT NULL
            AND sender_psid != ''
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS auto_reply_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keywords TEXT NOT NULL,
            reply_text TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS page_posts (
            post_id TEXT PRIMARY KEY,
            message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            permalink_url TEXT NOT NULL DEFAULT '',
            selected INTEGER NOT NULL DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS pending_facebook_pages (
            selection_id TEXT NOT NULL,
            page_id TEXT NOT NULL,
            page_name TEXT NOT NULL,
            access_token TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (selection_id, page_id)
        )
    """)

    conn.commit()
    conn.close()


def comment_exists(comment_id: str) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT 1 FROM comments WHERE comment_id = ?", (comment_id,)).fetchone()
    conn.close()
    return row is not None


def save_comment(
    comment_id: str,
    post_id: str,
    user_id: str,
    user_name: str,
    comment_text: str,
    matched_keyword: str,
    public_ok: bool,
    dm_ok: bool,
    status_note: str
) -> None:
    conn = get_connection()
    conn.execute("""
        INSERT INTO comments (
            comment_id, post_id, user_id, user_name, comment_text,
            matched_keyword, public_reply_sent, dm_sent, status_note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        comment_id,
        post_id,
        user_id,
        user_name,
        comment_text,
        matched_keyword,
        1 if public_ok else 0,
        1 if dm_ok else 0,
        status_note,
        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    ))
    conn.commit()
    conn.close()


def claim_imported_comment_reply(comment_id: str) -> bool:
    conn = get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE comments
            SET status_note = ?
            WHERE comment_id = ? AND status_note = ?
            """,
            ("Auto-reply in progress", comment_id, "Imported (not auto-replied)")
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_imported_comments(post_ids: Iterable[str]) -> list[ImportedComment]:
    selected_post_ids = sorted(post_ids)
    if not selected_post_ids:
        return []

    placeholders = ",".join("?" for _ in selected_post_ids)
    conn = get_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT comment_id, post_id, user_id, user_name, comment_text
            FROM comments
            WHERE status_note = ? AND post_id IN ({placeholders})
            ORDER BY created_at ASC, comment_id ASC
            """,
            ("Imported (not auto-replied)", *selected_post_ids)
        ).fetchall()
        return [cast(ImportedComment, dict(row)) for row in rows]
    finally:
        conn.close()


def update_comment_reply(
    comment_id: str,
    matched_keyword: str,
    public_ok: bool,
    dm_ok: bool,
    status_note: str
) -> bool:
    conn = get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE comments
            SET matched_keyword = ?, public_reply_sent = ?, dm_sent = ?, status_note = ?
            WHERE comment_id = ? AND status_note = 'Auto-reply in progress'
            """,
            (
                matched_keyword,
                1 if public_ok else 0,
                1 if dm_ok else 0,
                status_note,
                comment_id
            )
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def log_chat_message(
    sender_psid: str,
    direction: str,
    message_text: str,
    facebook_message_id: str | None = None,
    created_at: str | None = None
) -> None:
    conn = get_connection()
    conn.execute(
        """
        INSERT OR IGNORE INTO chat_messages (
            sender_psid, direction, message_text, created_at, facebook_message_id
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            sender_psid,
            direction,
            message_text,
            created_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            facebook_message_id
        )
    )
    if direction == "INCOMING" and sender_psid:
        conn.execute(
            "INSERT OR IGNORE INTO messenger_users (sender_psid) VALUES (?)",
            (sender_psid,)
        )
    conn.commit()
    conn.close()


def save_messenger_users(sender_psids: Iterable[str]) -> int:
    unique_psids = {sender_psid for sender_psid in sender_psids if sender_psid}
    if not unique_psids:
        return 0

    conn = get_connection()
    try:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO messenger_users (sender_psid) VALUES (?)",
            [(sender_psid,) for sender_psid in unique_psids]
        )
        conn.commit()
        return conn.total_changes - before
    finally:
        conn.close()


def save_messenger_messages(messages: Iterable[Mapping[str, Any]]) -> int:
    rows = []
    sender_psids: set[str] = set()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    for message in messages:
        sender_psid = message.get("sender_psid")
        direction = message.get("direction")
        if not sender_psid or direction not in ("INCOMING", "OUTGOING"):
            continue
        sender_psids.add(sender_psid)
        rows.append((
            sender_psid,
            direction,
            message.get("message_text") or "[Attachment/Media]",
            message.get("created_at") or now,
            message.get("facebook_message_id")
        ))
    if not rows:
        return 0

    conn = get_connection()
    try:
        before_messages = conn.total_changes
        conn.executemany(
            """
            INSERT OR IGNORE INTO chat_messages (
                sender_psid, direction, message_text, created_at, facebook_message_id
            ) VALUES (?, ?, ?, ?, ?)
            """,
            rows
        )
        inserted_messages = conn.total_changes - before_messages
        conn.executemany(
            "INSERT OR IGNORE INTO messenger_users (sender_psid) VALUES (?)",
            [(sender_psid,) for sender_psid in sender_psids]
        )
        conn.commit()
        return inserted_messages
    finally:
        conn.close()


def log_incoming_chat_if_first(
    sender_psid: str,
    message_text: str,
    facebook_message_id: str | None = None
) -> bool:
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        previous_message = conn.execute(
            """
            SELECT 1 FROM chat_messages
            WHERE sender_psid = ? AND direction = 'INCOMING'
            LIMIT 1
            """,
            (sender_psid,)
        ).fetchone()
        conn.execute(
            """
            INSERT OR IGNORE INTO chat_messages (
                sender_psid, direction, message_text, created_at, facebook_message_id
            ) VALUES (?, 'INCOMING', ?, ?, ?)
            """,
            (
                sender_psid,
                message_text,
                datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                facebook_message_id
            )
        )
        if sender_psid:
            conn.execute(
                "INSERT OR IGNORE INTO messenger_users (sender_psid) VALUES (?)",
                (sender_psid,)
            )
        conn.commit()
        return previous_message is None
    finally:
        conn.close()


def get_dashboard_page_counts() -> tuple[int, int]:
    conn = get_connection()
    try:
        comment_count = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        chat_count = conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]
        return comment_count, chat_count
    finally:
        conn.close()


def get_dashboard_data(
    comments_page: int = 1,
    chats_page: int = 1,
    page_size: int = 25
) -> tuple[list[CommentRecord], list[ChatRecord], DashboardStats]:
    if comments_page < 1 or chats_page < 1 or page_size < 1:
        raise ValueError("Dashboard page numbers and page size must be positive.")

    conn = get_connection()
    comments = conn.execute(
        "SELECT * FROM comments ORDER BY created_at DESC, comment_id DESC LIMIT ? OFFSET ?",
        (page_size, (comments_page - 1) * page_size)
    ).fetchall()
    chats = conn.execute(
        "SELECT * FROM chat_messages ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (page_size, (chats_page - 1) * page_size)
    ).fetchall()
    stats: DashboardStats = {
        "total_comments": conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
        "dms_sent": conn.execute("SELECT COUNT(*) FROM comments WHERE dm_sent = 1").fetchone()[0],
        "public_replies": conn.execute("SELECT COUNT(*) FROM comments WHERE public_reply_sent = 1").fetchone()[0],
        "active_chats": conn.execute("SELECT COUNT(*) FROM messenger_users").fetchone()[0]
    }
    conn.close()
    return (
        [cast(CommentRecord, dict(row)) for row in comments],
        [cast(ChatRecord, dict(row)) for row in chats],
        stats
    )


def get_auto_reply_rules() -> list[AutoReplyRule]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, keywords, reply_text, enabled FROM auto_reply_rules ORDER BY id"
        ).fetchall()
        return [cast(AutoReplyRule, dict(row)) for row in rows]
    finally:
        conn.close()


def save_auto_reply_rule(
    keywords: str,
    reply_text: str,
    enabled: bool,
    rule_id: int | None = None
) -> bool:
    conn = get_connection()
    try:
        if rule_id is None:
            cursor = conn.execute(
                "INSERT INTO auto_reply_rules (keywords, reply_text, enabled) VALUES (?, ?, ?)",
                (keywords, reply_text, int(enabled))
            )
        else:
            cursor = conn.execute(
                "UPDATE auto_reply_rules SET keywords = ?, reply_text = ?, enabled = ? WHERE id = ?",
                (keywords, reply_text, int(enabled), rule_id)
            )
            if cursor.rowcount == 0:
                return False
        conn.commit()
        return True
    finally:
        conn.close()


def delete_auto_reply_rule(rule_id: int) -> bool:
    conn = get_connection()
    try:
        cursor = conn.execute("DELETE FROM auto_reply_rules WHERE id = ?", (rule_id,))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def set_auto_reply_rule_enabled(rule_id: int, enabled: bool) -> bool:
    conn = get_connection()
    try:
        cursor = conn.execute(
            "UPDATE auto_reply_rules SET enabled = ? WHERE id = ?",
            (int(enabled), rule_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def match_auto_reply_rule(
    comment_text: str,
    rules: Sequence[AutoReplyRule]
) -> tuple[AutoReplyRule, str] | None:
    normalized_text = comment_text.casefold()
    for rule in rules:
        if not rule["enabled"]:
            continue
        for keyword in rule["keywords"].split(","):
            keyword = keyword.strip()
            if keyword and keyword.casefold() in normalized_text:
                return rule, keyword
    return None


def get_cached_page_posts() -> list[PagePost]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT post_id, message, created_at, permalink_url, selected "
            "FROM page_posts ORDER BY created_at DESC, post_id"
        ).fetchall()
        return [cast(PagePost, dict(row)) for row in rows]
    finally:
        conn.close()


def save_page_posts(posts: Iterable[Mapping[str, Any]]) -> None:
    conn = get_connection()
    try:
        for post in posts:
            post_id = post.get("id")
            if not post_id:
                continue
            message = post.get("message") or ""
            created_at = post.get("created_time") or ""
            permalink_url = post.get("permalink_url") or ""
            cursor = conn.execute(
                "UPDATE page_posts SET message = ?, created_at = ?, permalink_url = ? WHERE post_id = ?",
                (message, created_at, permalink_url, post_id)
            )
            if cursor.rowcount == 0:
                conn.execute(
                    "INSERT INTO page_posts (post_id, message, created_at, permalink_url) "
                    "VALUES (?, ?, ?, ?)",
                    (post_id, message, created_at, permalink_url)
                )
        conn.commit()
    finally:
        conn.close()


def get_selected_page_post_ids() -> set[str]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT post_id FROM page_posts WHERE selected = 1").fetchall()
        return {row["post_id"] for row in rows}
    finally:
        conn.close()


def set_selected_page_posts(post_ids: Iterable[str]) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE page_posts SET selected = 0")
        for post_id in set(post_ids):
            conn.execute(
                "UPDATE page_posts SET selected = 1 WHERE post_id = ?",
                (post_id,)
            )
        conn.commit()
    finally:
        conn.close()


def clear_cached_page_posts() -> None:
    conn = get_connection()
    try:
        conn.execute("DELETE FROM page_posts")
        conn.commit()
    finally:
        conn.close()


def save_pending_facebook_pages(
    selection_id: str,
    pages: Iterable[Mapping[str, Any]]
) -> int:
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(minutes=10)).isoformat()
    pending_pages = [
        (
            selection_id,
            page["id"],
            page.get("name") or "Facebook Page",
            page["access_token"],
            expires_at
        )
        for page in pages
        if page.get("id") and page.get("access_token")
    ]

    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM pending_facebook_pages WHERE expires_at <= ?",
            (now.isoformat(),)
        )
        conn.execute(
            "DELETE FROM pending_facebook_pages WHERE selection_id = ?",
            (selection_id,)
        )
        conn.executemany(
            """
            INSERT INTO pending_facebook_pages (
                selection_id, page_id, page_name, access_token, expires_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            pending_pages
        )
        conn.commit()
        return len(pending_pages)
    finally:
        conn.close()


def get_pending_facebook_pages(selection_id: str) -> list[PendingFacebookPageOption]:
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM pending_facebook_pages WHERE expires_at <= ?",
            (now,)
        )
        rows = conn.execute(
            """
            SELECT page_id, page_name
            FROM pending_facebook_pages
            WHERE selection_id = ? AND expires_at > ?
            ORDER BY page_name COLLATE NOCASE
            """,
            (selection_id, now)
        ).fetchall()
        conn.commit()
        return [cast(PendingFacebookPageOption, dict(row)) for row in rows]
    finally:
        conn.close()


def get_pending_facebook_page(
    selection_id: str,
    page_id: str
) -> PendingFacebookPage | None:
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM pending_facebook_pages WHERE expires_at <= ?",
            (now,)
        )
        row = conn.execute(
            """
            SELECT page_id, page_name, access_token
            FROM pending_facebook_pages
            WHERE selection_id = ? AND page_id = ? AND expires_at > ?
            """,
            (selection_id, page_id, now)
        ).fetchone()
        conn.commit()
        return cast(PendingFacebookPage, dict(row)) if row else None
    finally:
        conn.close()


def delete_pending_facebook_pages(selection_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM pending_facebook_pages WHERE selection_id = ?",
            (selection_id,)
        )
        conn.commit()
    finally:
        conn.close()
