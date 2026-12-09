import os
import hmac
import hashlib
import logging
import re
import secrets
import sqlite3
import threading
import requests
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from flask import Flask, request, render_template, abort, redirect, session, url_for, jsonify
from dotenv import load_dotenv, set_key
from werkzeug.wrappers import Request
from database import (
    init_db,
    comment_exists,
    save_comment,
    log_chat_message,
    log_incoming_chat_if_first,
    get_dashboard_data,
    get_dashboard_page_counts,
    get_imported_comments,
    save_messenger_messages,
    save_messenger_users,
    get_cached_page_posts,
    save_page_posts,
    clear_cached_page_posts,
    get_selected_page_post_ids,
    set_selected_page_posts,
    save_pending_facebook_pages,
    get_pending_facebook_pages,
    get_pending_facebook_page,
    delete_pending_facebook_pages,
    get_auto_reply_rules,
    claim_imported_comment_reply,
    update_comment_reply,
    save_auto_reply_rule,
    delete_auto_reply_rule,
    set_auto_reply_rule_enabled,
    match_auto_reply_rule
)
from facebook_api import (
    FacebookData,
    send_private_reply,
    send_messenger_reply,
    get_long_lived_user_token,
    get_facebook_token_permissions,
    get_facebook_pages,
    get_facebook_page_posts,
    get_facebook_messenger_conversations,
    get_facebook_messenger_messages,
    get_facebook_post_comments,
    get_facebook_user,
    resolve_facebook_share_link,
    parse_facebook_post_link,
    subscribe_page_to_webhooks,
    GRAPH_API_VERSION
)

DOTENV_PATH = Path(
    os.getenv("DOTENV_PATH", str(Path(__file__).resolve().with_name(".env")))
).expanduser()
_OAUTH_ENV_KEYS = ("APP_SECRET", "META_APP_ID", "META_LOGIN_CONFIG_ID")
_PROCESS_ENV_KEYS = {key for key in _OAUTH_ENV_KEYS if key in os.environ}
load_dotenv(dotenv_path=DOTENV_PATH, override=False)


class OAuthCallbackLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        sanitized = re.sub(
            r"(/auth/facebook/callback|/webhook)\?[^\s\"]+",
            r"\1?[REDACTED]",
            message
        )
        if sanitized != message:
            record.msg = sanitized
            record.args = ()
        return True


logging.getLogger("werkzeug").addFilter(OAuthCallbackLogFilter())

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
init_db()
AUTO_SYNC_INTERVAL_SECONDS = 60
AUTO_MESSENGER_SYNC_INTERVAL_SECONDS = 15 * 60
DASHBOARD_PAGE_SIZE = 25
_comment_sync_lock = threading.Lock()

PAGE_ID = os.getenv("PAGE_ID")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
APP_SECRET = os.getenv("APP_SECRET", "")
META_APP_ID = os.getenv("META_APP_ID")
META_LOGIN_CONFIG_ID = os.getenv("META_LOGIN_CONFIG_ID")
TRACKER_PASSWORD = os.getenv("TRACKER_PASSWORD", "")


def _oauth_config_source(key: str, value: str | None) -> str:
    if key in _PROCESS_ENV_KEYS:
        return "process"
    return "dotenv" if value else "missing"


def _log_oauth_configuration():
    app.logger.info(
        "Facebook OAuth config: env_file=app_directory/.env present=%s "
        "META_APP_ID_loaded=%s source=%s APP_SECRET_loaded=%s source=%s "
        "META_LOGIN_CONFIG_ID_loaded=%s source=%s",
        DOTENV_PATH.is_file(),
        bool(META_APP_ID),
        _oauth_config_source("META_APP_ID", META_APP_ID),
        bool(APP_SECRET),
        _oauth_config_source("APP_SECRET", APP_SECRET),
        bool(META_LOGIN_CONFIG_ID),
        _oauth_config_source("META_LOGIN_CONFIG_ID", META_LOGIN_CONFIG_ID)
    )


_log_oauth_configuration()


def verify_signature(req: Request) -> bool:
    if not APP_SECRET:
        return False
    signature = req.headers.get("X-Hub-Signature-256", "")
    if not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), req.data, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def match_keyword(comment_text: str) -> str | None:
    raw_keywords = os.getenv("TRIGGER_KEYWORDS", "ALL").strip()
    if raw_keywords.upper() == "ALL":
        return "ALL"
    keywords = [k.strip().lower() for k in raw_keywords.split(",") if k.strip()]
    lower_text = comment_text.lower()
    for kw in keywords:
        if kw in lower_text:
            return kw
    return None


def facebook_callback_url() -> str:
    host = (urlsplit(f"//{request.host}").hostname or "").lower()
    is_loopback = host == "localhost"
    if not is_loopback:
        try:
            is_loopback = ip_address(host).is_loopback
        except ValueError:
            pass
    if is_loopback:
        return url_for("facebook_callback", _external=True)
    return url_for("facebook_callback", _external=True, _scheme="https")


@app.before_request
def require_tracker_login():
    public_endpoints = {
        "tracker_login",
        "webhook_verify",
        "webhook_receive",
        "facebook_callback",
        "healthcheck",
        "static"
    }
    if not TRACKER_PASSWORD or request.endpoint in public_endpoints:
        return None
    if session.get("tracker_authenticated"):
        return None
    return redirect(url_for("tracker_login"))


@app.route("/login", methods=["GET", "POST"])
def tracker_login():
    if not TRACKER_PASSWORD:
        return redirect(url_for("dashboard"))

    csrf_token = session.setdefault("form_csrf_token", secrets.token_urlsafe(32))
    if request.method == "POST":
        verify_form_csrf()
        submitted_password = request.form.get("password", "")
        if hmac.compare_digest(submitted_password, TRACKER_PASSWORD):
            session["tracker_authenticated"] = True
            return redirect(url_for("dashboard"))
        return render_template(
            "login.html",
            csrf_token=csrf_token,
            login_failed=True
        ), 401

    return render_template("login.html", csrf_token=csrf_token, login_failed=False)


@app.route("/logout", methods=["POST"])
def tracker_logout():
    verify_form_csrf()
    session.pop("tracker_authenticated", None)
    return redirect(url_for("tracker_login"))


@app.route("/", methods=["GET"])
def dashboard():
    comments_total, chats_total = get_dashboard_page_counts()
    comments_pages = max(1, (comments_total + DASHBOARD_PAGE_SIZE - 1) // DASHBOARD_PAGE_SIZE)
    chats_pages = max(1, (chats_total + DASHBOARD_PAGE_SIZE - 1) // DASHBOARD_PAGE_SIZE)
    comments_page = _bounded_page_number(request.args.get("comments_page"), comments_pages)
    chats_page = _bounded_page_number(request.args.get("chats_page"), chats_pages)
    comments, chats, stats = get_dashboard_data(
        comments_page=comments_page,
        chats_page=chats_page,
        page_size=DASHBOARD_PAGE_SIZE
    )
    auto_reply_rules = get_auto_reply_rules()
    page_posts = get_cached_page_posts()
    connected = bool(os.getenv("PAGE_ACCESS_TOKEN") and os.getenv("PAGE_ID"))
    pending_selection_id = session.get("pending_page_selection_id")
    available_facebook_pages = (
        get_pending_facebook_pages(pending_selection_id)
        if pending_selection_id else []
    )
    if pending_selection_id and not available_facebook_pages:
        delete_pending_facebook_pages(pending_selection_id)
        session.pop("pending_page_selection_id", None)
        if request.args.get("facebook") == "choose_page":
            return redirect(url_for("dashboard") + "?facebook=page_selection_expired")
    csrf_token = session.setdefault("form_csrf_token", secrets.token_urlsafe(32))
    return render_template(
        "dashboard.html",
        comments=comments,
        chats=chats,
        stats=stats,
        auto_reply_rules=auto_reply_rules,
        page_posts=page_posts,
        comments_total=comments_total,
        comments_page=comments_page,
        comments_pages=comments_pages,
        chats_total=chats_total,
        chats_page=chats_page,
        chats_pages=chats_pages,
        page_size=DASHBOARD_PAGE_SIZE,
        selected_post_count=len(get_selected_page_post_ids()),
        available_facebook_pages=available_facebook_pages,
        post_status=request.args.get("posts"),
        csrf_token=csrf_token,
        facebook_connected=connected,
        facebook_page_name=os.getenv("FACEBOOK_PAGE_NAME"),
        facebook_user=session.get("facebook_user"),
        dashboard_password_enabled=bool(TRACKER_PASSWORD)
    )


@app.route("/api/dashboard-updates", methods=["GET"])
def dashboard_updates():
    comments_total, chats_total = get_dashboard_page_counts()
    comments_pages = max(1, (comments_total + DASHBOARD_PAGE_SIZE - 1) // DASHBOARD_PAGE_SIZE)
    chats_pages = max(1, (chats_total + DASHBOARD_PAGE_SIZE - 1) // DASHBOARD_PAGE_SIZE)
    comments_page = _bounded_page_number(request.args.get("comments_page"), comments_pages)
    chats_page = _bounded_page_number(request.args.get("chats_page"), chats_pages)
    comments, chats, stats = get_dashboard_data(
        comments_page=comments_page,
        chats_page=chats_page,
        page_size=DASHBOARD_PAGE_SIZE
    )
    return jsonify(
        comments=comments,
        chats=chats,
        stats=stats,
        comments_total=comments_total,
        chats_total=chats_total,
        comments_page=comments_page,
        comments_pages=comments_pages,
        chats_page=chats_page,
        chats_pages=chats_pages
    )


def _bounded_page_number(raw_page: str | None, page_count: int) -> int:
    try:
        page_number = int(raw_page or "1")
    except ValueError:
        page_number = 1
    return min(max(page_number, 1), page_count)


@app.route("/dashboard", methods=["GET"])
def dashboard_alias():
    return dashboard()


@app.route("/healthz", methods=["GET"])
def healthcheck():
    return {"status": "ok"}


def verify_form_csrf() -> None:
    expected = session.get("form_csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        abort(403)


def save_facebook_page_connection(page_id: str, page_name: str, page_token: str) -> None:
    previous_page_id = os.getenv("PAGE_ID", "")
    env_path = str(DOTENV_PATH)
    for key, value in (
        ("PAGE_ACCESS_TOKEN", page_token),
        ("PAGE_ID", page_id),
        ("FACEBOOK_PAGE_NAME", page_name)
    ):
        success, _, _ = set_key(env_path, key, value)
        if not success:
            raise OSError(f"Could not save {key} to the environment file")

    os.environ["PAGE_ACCESS_TOKEN"] = page_token
    os.environ["PAGE_ID"] = page_id
    os.environ["FACEBOOK_PAGE_NAME"] = page_name
    if previous_page_id != page_id:
        clear_cached_page_posts()


@app.route("/auto-replies/save", methods=["POST"])
def save_auto_reply():
    verify_form_csrf()
    raw_keywords = request.form.get("keywords", "")
    reply_text = request.form.get("reply_text", "").strip()
    rule_id_value = request.form.get("rule_id", "").strip()
    enabled = request.form.get("enabled") == "on"

    keywords: list[str] = []
    seen: set[str] = set()
    for keyword in raw_keywords.split(","):
        keyword = keyword.strip()
        normalized = keyword.casefold()
        if keyword and normalized not in seen:
            keywords.append(keyword)
            seen.add(normalized)
    if not keywords or not reply_text:
        return redirect(url_for("dashboard") + "?rules=invalid")

    try:
        rule_id = int(rule_id_value) if rule_id_value else None
    except ValueError:
        return redirect(url_for("dashboard") + "?rules=invalid")

    saved = save_auto_reply_rule(",".join(keywords), reply_text, enabled, rule_id)
    status = "saved" if saved else "not_found"
    return redirect(url_for("dashboard") + "?rules=" + status)


@app.route("/auto-replies/<int:rule_id>/delete", methods=["POST"])
def remove_auto_reply(rule_id: int):
    verify_form_csrf()
    deleted = delete_auto_reply_rule(rule_id)
    status = "deleted" if deleted else "not_found"
    return redirect(url_for("dashboard") + "?rules=" + status)


@app.route("/auto-replies/<int:rule_id>/toggle", methods=["POST"])
def toggle_auto_reply(rule_id: int):
    verify_form_csrf()
    enabled = request.form.get("enabled") == "1"
    updated = set_auto_reply_rule_enabled(rule_id, enabled)
    status = "updated" if updated else "not_found"
    return redirect(url_for("dashboard") + "?rules=" + status)


@app.route("/posts/refresh", methods=["POST"])
def refresh_page_posts():
    verify_form_csrf()
    page_id = os.getenv("PAGE_ID")
    page_token = os.getenv("PAGE_ACCESS_TOKEN")
    if not page_id or not page_token:
        return redirect(url_for("dashboard") + "?posts=not_connected")

    try:
        posts, response = get_facebook_page_posts(page_id, page_token)
    except requests.RequestException:
        app.logger.exception("Failed to fetch Facebook Page posts")
        return redirect(url_for("dashboard") + "?posts=fetch_failed")

    if posts is None:
        error = response.get("error", {})
        error_code = error.get("code", "unknown")
        app.logger.error(
            "Facebook returned an error while fetching Page posts with code %s: %s",
            error_code,
            error.get("message", "Unknown Facebook API error")
        )
        status = "token_expired" if error_code == 190 else "fetch_failed"
        return redirect(url_for("dashboard") + "?posts=" + status)

    save_page_posts(posts)
    status = "refreshed" if posts else "empty"
    return redirect(url_for("dashboard") + "?posts=" + status)


@app.route("/posts/select", methods=["POST"])
def select_page_posts():
    verify_form_csrf()
    set_selected_page_posts(request.form.getlist("post_ids"))
    return redirect(url_for("dashboard") + "?posts=selection_saved")


@app.route("/posts/add-link", methods=["POST"])
def add_page_post_link():
    verify_form_csrf()
    post_url = request.form.get("post_url", "").strip()
    try:
        post_url = resolve_facebook_share_link(post_url)
        post_id = parse_facebook_post_link(post_url, os.getenv("PAGE_ID"))
    except requests.RequestException:
        app.logger.exception("Failed to resolve Facebook share link")
        return redirect(url_for("dashboard") + "?posts=link_resolve_failed")
    except ValueError:
        return redirect(url_for("dashboard") + "?posts=invalid_link")

    existing_post = next(
        (post for post in get_cached_page_posts() if post["post_id"] == post_id),
        None
    )
    save_page_posts([{
        "id": post_id,
        "message": existing_post["message"] if existing_post else "Post added from link",
        "created_time": existing_post["created_at"] if existing_post else "",
        "permalink_url": post_url
    }])
    return redirect(url_for("dashboard") + "?posts=link_added")


@app.route("/comments/sync", methods=["POST"])
def sync_selected_post_comments():
    verify_form_csrf()
    status = _sync_selected_post_comments()
    return redirect(url_for("dashboard") + "?comments=" + status)


def _process_imported_comment_replies() -> tuple[str, int]:
    page_id = os.getenv("PAGE_ID")
    page_token = os.getenv("PAGE_ACCESS_TOKEN")
    if not page_id or not page_token:
        return "not_connected", 0
    if not META_APP_ID or not APP_SECRET:
        app.logger.error("Cannot auto-reply to imported comments: Meta app credentials are missing")
        return "permission_check_failed", 0

    pending_comments = get_imported_comments(get_selected_page_post_ids())
    if not pending_comments:
        return "no_imports", 0

    try:
        permissions, response = get_facebook_token_permissions(
            page_token,
            META_APP_ID,
            APP_SECRET
        )
    except requests.RequestException:
        app.logger.exception("Failed to verify Facebook Page token permissions")
        return "permission_check_failed", 0

    if permissions is None:
        error_code = response.get("error", {}).get("code", "unknown")
        app.logger.error(
            "Facebook Page token permission check failed with code %s",
            error_code
        )
        return "permission_check_failed", 0
    if "pages_manage_engagement" not in permissions:
        app.logger.error(
            "Cannot auto-reply to imported comments: Page token lacks pages_manage_engagement"
        )
        return "permission_missing", 0

    attempted_count = 0
    for comment in pending_comments:
        if not claim_imported_comment_reply(comment["comment_id"]):
            continue

        matched, public_ok, dm_ok, status_note = _attempt_comment_replies(
            comment["post_id"],
            comment["comment_id"],
            comment["user_id"],
            comment["user_name"],
            comment["comment_text"]
        )
        if not update_comment_reply(
            comment["comment_id"],
            matched,
            public_ok,
            dm_ok,
            status_note
        ):
            app.logger.error(
                "Could not save the reply result for imported comment %s",
                comment["comment_id"]
            )
        attempted_count += 1

    return "processed", attempted_count


def _sync_selected_post_comments() -> str:
    with _comment_sync_lock:
        return _perform_selected_post_comment_sync()


def _perform_selected_post_comment_sync() -> str:
    page_id = os.getenv("PAGE_ID")
    page_token = os.getenv("PAGE_ACCESS_TOKEN")
    selected_post_ids = get_selected_page_post_ids()
    if not page_id or not page_token:
        return "not_connected"
    if not selected_post_ids:
        return "no_posts"

    imported_count = 0
    failed_post_count = 0
    inaccessible_post_count = 0
    expired_token_count = 0
    for post_id in selected_post_ids:
        try:
            comments, response = get_facebook_post_comments(post_id, page_token)
        except requests.RequestException:
            app.logger.exception("Failed to fetch comments for selected post")
            failed_post_count += 1
            continue

        if comments is None:
            error = response.get("error", {})
            error_code = error.get("code", "unknown")
            error_message = error.get("message", "Unknown Facebook API error")
            app.logger.error(
                "Facebook comment sync failed for a selected post with code %s: %s",
                error_code,
                error_message
            )
            failed_post_count += 1
            if error_code == 100:
                inaccessible_post_count += 1
            elif error_code == 190:
                expired_token_count += 1
            continue

        for comment in comments:
            comment_id = comment.get("id")
            if not comment_id or comment_exists(comment_id):
                continue
            author = comment.get("from", {})
            if author.get("id") == page_id:
                continue
            save_comment(
                comment_id,
                post_id,
                author.get("id", ""),
                author.get("name", "there"),
                comment.get("message", "") or "",
                "NONE",
                False,
                False,
                "Imported (not auto-replied)"
            )
            imported_count += 1

    if failed_post_count:
        if imported_count:
            status = "fetch_partial"
        elif expired_token_count == failed_post_count:
            status = "token_expired"
        elif inaccessible_post_count == failed_post_count:
            status = "post_unavailable"
        else:
            status = "fetch_failed"
    else:
        status = "synced" if imported_count else "no_new_comments"

    reply_status, attempted_reply_count = _process_imported_comment_replies()
    if reply_status != "no_imports":
        app.logger.info(
            "Automatic imported-comment replies: status=%s attempted=%s",
            reply_status,
            attempted_reply_count
        )
    return status


def _automatic_comment_sync_worker(stop_event: threading.Event) -> None:
    while True:
        try:
            status = _sync_selected_post_comments()
        except (requests.RequestException, sqlite3.Error):
            app.logger.exception("Automatic selected-post comment sync failed")
        else:
            if status != "no_new_comments":
                app.logger.info("Automatic selected-post comment sync completed: %s", status)

        if stop_event.wait(AUTO_SYNC_INTERVAL_SECONDS):
            return


def start_automatic_comment_sync() -> threading.Thread:
    worker = threading.Thread(
        target=_automatic_comment_sync_worker,
        args=(threading.Event(),),
        name="automatic-comment-sync",
        daemon=True
    )
    worker.start()
    app.logger.info(
        "Automatic selected-post comment sync enabled; interval=%s seconds",
        AUTO_SYNC_INTERVAL_SECONDS
    )
    return worker


def _format_messenger_created_at(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        created_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _sync_messenger_users() -> tuple[str, int, int]:
    page_id = os.getenv("PAGE_ID")
    page_token = os.getenv("PAGE_ACCESS_TOKEN")
    if not page_id or not page_token:
        return "not_connected", 0, 0

    try:
        conversations, response = get_facebook_messenger_conversations(
            page_id,
            page_token
        )
    except requests.RequestException:
        app.logger.exception("Failed to fetch Facebook Messenger conversations")
        return "fetch_failed", 0, 0

    if conversations is None:
        error = response.get("error", {})
        app.logger.error(
            "Facebook Messenger contact sync failed with code %s: %s",
            error.get("code", "unknown"),
            error.get("message", "Unknown Facebook API error")
        )
        return "fetch_failed", 0, 0

    sender_psids: set[str] = set()
    messenger_messages: list[dict[str, str]] = []
    successful_conversation_count = 0
    failed_conversation_count = 0
    for conversation in conversations:
        participants = conversation.get("participants", {})
        if not isinstance(participants, Mapping):
            continue
        participant_rows = participants.get("data", [])
        if not isinstance(participant_rows, list):
            continue
        for participant in participant_rows:
            if not isinstance(participant, Mapping):
                continue
            sender_psid = participant.get("id")
            if isinstance(sender_psid, str) and sender_psid and sender_psid != page_id:
                sender_psids.add(sender_psid)

        conversation_id = conversation.get("id")
        if not isinstance(conversation_id, str) or not conversation_id:
            continue
        try:
            messages, message_response = get_facebook_messenger_messages(
                conversation_id,
                page_token
            )
        except requests.RequestException:
            app.logger.exception("Failed to fetch messages for a Messenger conversation")
            failed_conversation_count += 1
            continue

        if messages is None:
            error = message_response.get("error", {})
            app.logger.error(
                "Facebook Messenger message sync failed with code %s: %s",
                error.get("code", "unknown"),
                error.get("message", "Unknown Facebook API error")
            )
            failed_conversation_count += 1
            continue

        successful_conversation_count += 1
        conversation_psids = [
            participant.get("id")
            for participant in participant_rows
            if isinstance(participant, Mapping)
            and isinstance(participant.get("id"), str)
            and participant.get("id")
            and participant.get("id") != page_id
        ]
        for message in messages:
            sender = message.get("from", {})
            if not isinstance(sender, Mapping):
                continue
            message_sender_id = sender.get("id")
            if not isinstance(message_sender_id, str) or not message_sender_id:
                continue
            if message_sender_id == page_id:
                if not conversation_psids:
                    continue
                sender_psid = conversation_psids[0]
                direction = "OUTGOING"
            else:
                sender_psid = message_sender_id
                sender_psids.add(sender_psid)
                direction = "INCOMING"
            facebook_message_id = message.get("id")
            messenger_messages.append({
                "sender_psid": sender_psid,
                "direction": direction,
                "message_text": message.get("message") or "[Attachment/Media]",
                "created_at": _format_messenger_created_at(message.get("created_time")),
                "facebook_message_id": (
                    facebook_message_id if isinstance(facebook_message_id, str) else ""
                )
            })

    users_added = save_messenger_users(sender_psids)
    messages_added = save_messenger_messages(messenger_messages)
    if failed_conversation_count:
        status = "fetch_partial" if successful_conversation_count else "fetch_failed"
    else:
        status = "synced"
    return status, users_added, messages_added


def _automatic_messenger_sync_worker(stop_event: threading.Event) -> None:
    while True:
        try:
            status, users_added, messages_added = _sync_messenger_users()
        except sqlite3.Error:
            app.logger.exception("Automatic Messenger contact sync failed")
        else:
            if status != "not_connected":
                app.logger.info(
                    "Automatic Messenger history sync completed: status=%s users_added=%s "
                    "messages_added=%s",
                    status,
                    users_added,
                    messages_added
                )

        if stop_event.wait(AUTO_MESSENGER_SYNC_INTERVAL_SECONDS):
            return


def start_automatic_messenger_sync() -> threading.Thread:
    worker = threading.Thread(
        target=_automatic_messenger_sync_worker,
        args=(threading.Event(),),
        name="automatic-messenger-sync",
        daemon=True
    )
    worker.start()
    app.logger.info(
        "Automatic Messenger contact sync enabled; interval=%s seconds",
        AUTO_MESSENGER_SYNC_INTERVAL_SECONDS
    )
    return worker


def start_facebook_login(page_selection: bool = False):
    if not META_APP_ID or not APP_SECRET:
        return redirect(url_for("dashboard") + "?facebook=failed")
    if page_selection and not META_LOGIN_CONFIG_ID:
        return redirect(url_for("dashboard") + "?facebook=business_login_required")

    previous_selection_id = session.pop("pending_page_selection_id", None)
    if previous_selection_id:
        delete_pending_facebook_pages(previous_selection_id)

    state = secrets.token_urlsafe(24)
    login_mode = "business" if META_LOGIN_CONFIG_ID else "basic"
    session["facebook_oauth_state"] = state
    session["facebook_oauth_mode"] = login_mode
    session["facebook_oauth_purpose"] = "page_selection" if page_selection else "login"
    redirect_uri = facebook_callback_url()
    params = {
        "client_id": META_APP_ID,
        "redirect_uri": redirect_uri,
        "state": state,
        "response_type": "code"
    }
    if META_LOGIN_CONFIG_ID:
        params["config_id"] = META_LOGIN_CONFIG_ID
        params["override_default_response_type"] = "true"
    else:
        params["scope"] = "public_profile"
    return redirect(f"https://www.facebook.com/{GRAPH_API_VERSION}/dialog/oauth?" + urlencode(params))


@app.route("/auth/facebook")
def facebook_login():
    return start_facebook_login()


@app.route("/auth/facebook/select-page", methods=["GET"])
def facebook_page_selection_login():
    return start_facebook_login(page_selection=True)


@app.route("/auth/facebook/callback")
def facebook_callback():
    state = request.args.get("state")
    if not state or state != session.pop("facebook_oauth_state", None):
        session.pop("facebook_oauth_mode", None)
        session.pop("facebook_oauth_purpose", None)
        return redirect(url_for("dashboard") + "?facebook=invalid_state")
    login_mode = session.pop("facebook_oauth_mode", "business")
    login_purpose = session.pop("facebook_oauth_purpose", "login")

    error = request.args.get("error")
    if error:
        return redirect(url_for("dashboard") + "?facebook=denied")

    code = request.args.get("code")
    if not code:
        return redirect(url_for("dashboard") + "?facebook=failed")
    if not META_APP_ID or not APP_SECRET:
        return redirect(url_for("dashboard") + "?facebook=failed")

    redirect_uri = facebook_callback_url()
    try:
        token_res = requests.get(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/oauth/access_token",
            params={
                "client_id": META_APP_ID,
                "redirect_uri": redirect_uri,
                "client_secret": APP_SECRET,
                "code": code
            },
            timeout=10
        )
        token_data = token_res.json()
        if token_res.status_code != 200:
            error = token_data.get("error", {})
            callback_url = urlsplit(redirect_uri)
            app.logger.error(
                "Facebook OAuth token exchange failed with HTTP %s (code %s): %s "
                "(app_id_loaded=%s, app_secret_loaded=%s, callback_scheme=%s, callback_host=%s)",
                token_res.status_code,
                error.get("code", "unknown"),
                error.get("message", "No error details returned"),
                bool(META_APP_ID),
                bool(APP_SECRET),
                callback_url.scheme,
                callback_url.hostname
            )
            return redirect(url_for("dashboard") + "?facebook=failed")

        short_token = token_data.get("access_token")
        long_token, _ = get_long_lived_user_token(META_APP_ID, APP_SECRET, short_token)
        if not long_token:
            long_token = short_token

        if login_mode == "basic":
            user, _ = get_facebook_user(long_token)
            if not user:
                return redirect(url_for("dashboard") + "?facebook=failed")
            session["facebook_user"] = {
                "id": user["id"],
                "name": user.get("name", "Facebook")
            }
            return redirect(url_for("dashboard") + "?facebook=basic_connected")

        pages, _ = get_facebook_pages(long_token)
        if not pages:
            return redirect(url_for("dashboard") + "?facebook=no_pages")

        if login_purpose == "page_selection":
            selection_id = secrets.token_urlsafe(32)
            if not save_pending_facebook_pages(selection_id, pages):
                return redirect(url_for("dashboard") + "?facebook=no_pages")
            session["pending_page_selection_id"] = selection_id
            session.pop("facebook_user", None)
            return redirect(url_for("dashboard") + "?facebook=choose_page")

        preferred_page_id = os.getenv("PAGE_ID")
        selected_page = next((page for page in pages if page["id"] == preferred_page_id), pages[0])
        page_id = selected_page["id"]
        page_token = selected_page["access_token"]
        page_name = selected_page["name"]

        save_facebook_page_connection(page_id, page_name, page_token)
        session.pop("facebook_user", None)
    except requests.RequestException:
        app.logger.error("Facebook OAuth or Page discovery request failed")
        return redirect(url_for("dashboard") + "?facebook=failed")
    except OSError:
        app.logger.exception("Failed to save the selected Facebook Page")
        return redirect(url_for("dashboard") + "?facebook=save_failed")

    try:
        subscribed, subscription_response = subscribe_page_to_webhooks(page_id, page_token)
    except requests.RequestException:
        app.logger.exception("Failed to subscribe Facebook Page webhooks")
        return redirect(url_for("dashboard") + "?facebook=webhook_setup_failed")
    if not subscribed:
        error_code = subscription_response.get("error", {}).get("code", "unknown")
        app.logger.error("Facebook Page webhook subscription failed with code %s", error_code)
        return redirect(url_for("dashboard") + "?facebook=webhook_setup_failed")

    return redirect(url_for("dashboard") + "?facebook=connected")


@app.route("/auth/facebook/select-page", methods=["POST"])
def select_facebook_page():
    verify_form_csrf()
    selection_id = session.get("pending_page_selection_id")
    page_id = request.form.get("page_id", "")
    if not isinstance(selection_id, str) or not selection_id:
        session.pop("pending_page_selection_id", None)
        return redirect(url_for("dashboard") + "?facebook=page_selection_expired")

    selected_page = get_pending_facebook_page(selection_id, page_id) if page_id else None
    if not selected_page:
        if selection_id:
            delete_pending_facebook_pages(selection_id)
        session.pop("pending_page_selection_id", None)
        return redirect(url_for("dashboard") + "?facebook=page_selection_expired")

    try:
        save_facebook_page_connection(
            selected_page["page_id"],
            selected_page["page_name"],
            selected_page["access_token"]
        )
    except OSError:
        app.logger.exception("Failed to save the selected Facebook Page")
        return redirect(url_for("dashboard") + "?facebook=save_failed")

    delete_pending_facebook_pages(selection_id)
    session.pop("pending_page_selection_id", None)
    session.pop("facebook_user", None)
    try:
        subscribed, subscription_response = subscribe_page_to_webhooks(
            selected_page["page_id"],
            selected_page["access_token"]
        )
    except requests.RequestException:
        app.logger.exception("Failed to subscribe Facebook Page webhooks")
        return redirect(url_for("dashboard") + "?facebook=webhook_setup_failed")
    if not subscribed:
        error_code = subscription_response.get("error", {}).get("code", "unknown")
        app.logger.error("Facebook Page webhook subscription failed with code %s", error_code)
        return redirect(url_for("dashboard") + "?facebook=webhook_setup_failed")

    return redirect(url_for("dashboard") + "?facebook=page_selected")


@app.route("/auth/facebook/disconnect", methods=["POST"])
def facebook_disconnect():
    verify_form_csrf()
    env_path = str(DOTENV_PATH)
    for key in ("PAGE_ACCESS_TOKEN", "PAGE_ID", "FACEBOOK_PAGE_NAME"):
        set_key(env_path, key, "")
        os.environ.pop(key, None)
    return redirect(url_for("dashboard") + "?facebook=disconnected")


@app.route("/webhook", methods=["GET"])
def webhook_verify():
    provided_token = request.args.get("hub.verify_token", "")
    challenge = request.args.get("hub.challenge")
    if (
        VERIFY_TOKEN
        and request.args.get("hub.mode") == "subscribe"
        and hmac.compare_digest(provided_token, VERIFY_TOKEN)
        and challenge is not None
    ):
        return challenge, 200
    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def webhook_receive():
    if not verify_signature(request):
        abort(403)

    data = request.get_json()
    if data.get("object") != "page":
        return "Not Found", 404

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            val = change.get("value", {})
            if (
                change.get("field") == "feed"
                and val.get("item") == "comment"
                and val.get("verb") == "add"
                and val.get("from", {}).get("id") != os.getenv("PAGE_ID")
            ):
                handle_new_comment(val)

        for event in entry.get("messaging", []):
            if "message" in event and not event["message"].get("is_echo"):
                handle_incoming_chat(event)

    return "EVENT_RECEIVED", 200


def auto_reply_to_comment(
    post_id: str,
    comment_id: str,
    user_id: str,
    user_name: str,
    comment_text: str
) -> tuple[str, bool, bool, str]:
    if user_id == os.getenv("PAGE_ID"):
        return "NONE", False, False, "Skipped (Page comment)"

    if post_id not in get_selected_page_post_ids():
        return "NONE", False, False, "Skipped (post not selected)"

    rules = get_auto_reply_rules()
    matched_rule = match_auto_reply_rule(comment_text, rules) if rules else None
    if matched_rule:
        rule, matched = matched_rule
        reply_template = rule["reply_text"]
    else:
        matched = match_keyword(comment_text) or "ALL"
        reply_template = os.getenv(
            "PRIVATE_DM_TEXT",
            os.getenv("PUBLIC_REPLY_TEXT", "")
        )

    if not reply_template.strip():
        return matched, False, False, "Skipped (no reply text configured)"

    reply_text = reply_template.format(name=user_name)
    dm_ok, dm_error = _send_comment_reply_channel(
        send_private_reply,
        comment_id,
        reply_text,
        "Private DM"
    )
    status_note = "Private DM sent" if dm_ok else (dm_error or "Private DM failed")
    return matched, False, dm_ok, status_note


def _send_comment_reply_channel(
    sender: Callable[[str, str], tuple[bool, FacebookData]],
    comment_id: str,
    reply_text: str,
    channel_name: str
) -> tuple[bool, str | None]:
    try:
        sent, response = sender(comment_id, reply_text)
    except requests.RequestException:
        app.logger.exception("%s request failed for a Facebook comment", channel_name)
        return False, f"{channel_name} request failed; not retried"
    if sent:
        return True, None
    error_message = response.get("error", {}).get("message", "API Error")
    return False, f"{channel_name} failed: {error_message}"


def _attempt_comment_replies(
    post_id: str,
    comment_id: str,
    user_id: str,
    user_name: str,
    comment_text: str
) -> tuple[str, bool, bool, str]:
    try:
        return auto_reply_to_comment(
            post_id,
            comment_id,
            user_id,
            user_name,
            comment_text
        )
    except requests.RequestException:
        app.logger.exception("Comment reply request failed")
        return "NONE", False, False, "Comment reply request failed; not retried"


def handle_new_comment(val: Mapping[str, Any]) -> None:
    comment_id = val.get("comment_id")
    if not comment_id:
        return

    post_id = val.get("post_id", "")
    user_id = val.get("from", {}).get("id", "")
    user_name = val.get("from", {}).get("name", "there")
    comment_text = val.get("message", "")

    if comment_exists(comment_id):
        if not claim_imported_comment_reply(comment_id):
            return
        matched, public_ok, dm_ok, status_note = _attempt_comment_replies(
            post_id,
            comment_id,
            user_id,
            user_name,
            comment_text
        )
        update_comment_reply(
            comment_id,
            matched,
            public_ok,
            dm_ok,
            status_note
        )
        return

    matched, public_ok, dm_ok, status_note = _attempt_comment_replies(
        post_id,
        comment_id,
        user_id,
        user_name,
        comment_text
    )
    save_comment(comment_id, post_id, user_id, user_name, comment_text, matched, public_ok, dm_ok, status_note)


def handle_incoming_chat(event: Mapping[str, Any]) -> None:
    sender_psid = event["sender"]["id"]
    message = event["message"]
    user_msg = message.get("text", "[Attachment/Media]")
    if not log_incoming_chat_if_first(sender_psid, user_msg, message.get("mid")):
        return

    reply_text = "Thanks for messaging us! A team member will assist you shortly."
    try:
        ok, response = send_messenger_reply(sender_psid, reply_text)
    except requests.RequestException:
        app.logger.exception("Initial Messenger reply request failed")
        return
    if ok:
        log_chat_message(
            sender_psid,
            "OUTGOING",
            reply_text,
            response.get("message_id")
        )
    else:
        error_message = response.get("error", {}).get("message", "Unknown Meta API error")
        app.logger.error("Initial Messenger reply failed: %s", error_message)


if __name__ == "__main__":
    start_automatic_comment_sync()
    start_automatic_messenger_sync()
    app.run(host="0.0.0.0", port=5000, debug=False)
