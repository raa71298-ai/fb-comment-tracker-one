import os
import requests
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

GRAPH_API_VERSION = "v27.0"
GRAPH_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"}


FacebookData = dict[str, Any]


def resolve_facebook_share_link(post_url: str) -> str:
    current_url = post_url.strip()
    for _ in range(5):
        parsed = urlparse(current_url)
        if parsed.scheme != "https" or parsed.hostname not in FACEBOOK_HOSTS:
            raise ValueError("Share links must redirect to a Facebook post.")
        if "access_token" in parse_qs(parsed.query):
            raise ValueError("Facebook post links must not contain access tokens.")
        if not parsed.path.startswith("/share/"):
            return current_url

        response = requests.get(
            current_url,
            allow_redirects=False,
            stream=True,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        try:
            if response.status_code not in (301, 302, 303, 307, 308):
                raise ValueError("Facebook share link did not resolve to a post.")
            location = response.headers.get("Location")
            if not location:
                raise ValueError("Facebook share link did not resolve to a post.")
            current_url = urljoin(current_url, location)
        finally:
            response.close()

    raise ValueError("Facebook share link has too many redirects.")


def parse_facebook_post_link(post_url: str, page_id: str | None = None) -> str:
    parsed = urlparse(post_url.strip())
    if parsed.scheme != "https" or parsed.hostname not in FACEBOOK_HOSTS:
        raise ValueError("Enter an HTTPS Facebook post link.")

    query = parse_qs(parsed.query)
    if "access_token" in query:
        raise ValueError("Facebook post links must not contain access tokens.")

    owner_id = None
    raw_post_id = None
    story_fbid = query.get("story_fbid", [None])[0]
    query_page_id = query.get("id", [None])[0]
    if story_fbid and query_page_id:
        owner_id = query_page_id
        raw_post_id = story_fbid
    else:
        path_parts = [part for part in parsed.path.split("/") if part]
        for marker in ("posts", "reel"):
            if marker in path_parts:
                marker_index = path_parts.index(marker)
                if marker_index + 1 < len(path_parts):
                    raw_post_id = path_parts[marker_index + 1]
                    if marker_index and path_parts[marker_index - 1].isdigit():
                        owner_id = path_parts[marker_index - 1]
                break

    if not raw_post_id:
        raise ValueError("The Facebook post ID could not be read from this link.")

    if "_" in raw_post_id:
        linked_page_id, post_id = raw_post_id.split("_", 1)
        if not linked_page_id.isdigit() or not post_id.isdigit():
            raise ValueError("The Facebook post ID is invalid.")
        if owner_id and owner_id != linked_page_id:
            raise ValueError("The Facebook post link has conflicting Page IDs.")
        owner_id = linked_page_id
        raw_post_id = post_id
    elif not raw_post_id.isdigit():
        raise ValueError("The Facebook post ID is invalid.")

    if owner_id and page_id and owner_id != page_id:
        raise ValueError("This post link belongs to a different Page.")

    owner_id = owner_id or page_id
    if not owner_id or not owner_id.isdigit():
        raise ValueError("A connected Page ID is required for this post link.")

    return f"{owner_id}_{raw_post_id}"


def get_long_lived_user_token(
    app_id: str,
    app_secret: str,
    short_lived_token: str
) -> tuple[str | None, FacebookData]:
    url = f"{GRAPH_URL}/oauth/access_token"
    res = requests.get(url, params={
        "grant_type": "fb_exchange_token",
        "client_id": app_id,
        "client_secret": app_secret,
        "fb_exchange_token": short_lived_token
    }, timeout=10)
    data = res.json()
    if res.status_code != 200:
        return None, data
    return data.get("access_token"), data


def get_facebook_token_permissions(
    token: str,
    app_id: str,
    app_secret: str
) -> tuple[set[str] | None, FacebookData]:
    response = requests.get(
        f"{GRAPH_URL}/debug_token",
        params={
            "input_token": token,
            "access_token": f"{app_id}|{app_secret}"
        },
        timeout=10
    )
    data = response.json()
    if response.status_code != 200:
        return None, data

    token_data = data.get("data", {})
    if (
        not token_data.get("is_valid")
        or str(token_data.get("app_id", "")) != str(app_id)
    ):
        return None, data
    return set(token_data.get("scopes", [])), data


def get_facebook_pages(
    user_token: str
) -> tuple[list[FacebookData] | None, FacebookData]:
    url = f"{GRAPH_URL}/me/accounts"
    res = requests.get(url, params={
        "access_token": user_token,
        "fields": "id,name,access_token,tasks"
    }, timeout=10)
    data = res.json()
    if res.status_code != 200:
        return None, data
    return data.get("data", []), data


def get_facebook_page_posts(
    page_id: str,
    page_token: str
) -> tuple[list[FacebookData] | None, FacebookData]:
    url = f"{GRAPH_URL}/{page_id}/feed"
    res = requests.get(url, params={
        "access_token": page_token,
        "fields": "id,message,created_time,permalink_url,is_published",
        "limit": 50
    }, timeout=10)
    data = res.json()
    if res.status_code != 200:
        return None, data
    posts = [post for post in data.get("data", []) if post.get("is_published")]
    return posts, data


def get_facebook_messenger_conversations(
    page_id: str,
    page_token: str
) -> tuple[list[FacebookData] | None, FacebookData]:
    url = f"{GRAPH_URL}/{page_id}/conversations"
    params = {
        "access_token": page_token,
        "platform": "messenger",
        "fields": "participants",
        "limit": 100
    }
    conversations: list[FacebookData] = []
    seen_cursors: set[str] = set()
    last_response: FacebookData = {}

    while True:
        response = requests.get(url, params=params, timeout=10)
        data = response.json()
        last_response = data
        if response.status_code != 200:
            return None, data

        page_conversations = data.get("data", [])
        conversations.extend(page_conversations)
        cursor = data.get("paging", {}).get("cursors", {}).get("after")
        if not page_conversations or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        params["after"] = cursor

    return conversations, last_response


def get_facebook_messenger_messages(
    conversation_id: str,
    page_token: str
) -> tuple[list[FacebookData] | None, FacebookData]:
    url = f"{GRAPH_URL}/{conversation_id}/messages"
    params = {
        "access_token": page_token,
        "fields": "id,message,from,created_time",
        "limit": 100
    }
    messages: list[FacebookData] = []
    seen_cursors: set[str] = set()
    last_response: FacebookData = {}

    while True:
        response = requests.get(url, params=params, timeout=10)
        data = response.json()
        last_response = data
        if response.status_code != 200:
            return None, data

        page_messages = data.get("data", [])
        messages.extend(page_messages)
        cursor = data.get("paging", {}).get("cursors", {}).get("after")
        if not page_messages or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        params["after"] = cursor

    return messages, last_response


def get_facebook_post_comments(
    post_id: str,
    page_token: str
) -> tuple[list[FacebookData] | None, FacebookData]:
    object_ids = [post_id]
    if "_" in post_id:
        page_post_suffix = post_id.rsplit("_", 1)[1]
        if page_post_suffix.isdigit():
            object_ids.append(page_post_suffix)

    data = {}
    for object_id in object_ids:
        response = requests.get(
            f"{GRAPH_URL}/{object_id}/comments",
            params={
                "access_token": page_token,
                "fields": "id,message,from,created_time",
                "limit": 100
            },
            timeout=10
        )
        data = response.json()
        if response.status_code == 200:
            return data.get("data", []), data
        if data.get("error", {}).get("code") != 100:
            return None, data
    return None, data


def subscribe_page_to_webhooks(
    page_id: str,
    page_token: str
) -> tuple[bool, FacebookData]:
    response = requests.post(
        f"{GRAPH_URL}/{page_id}/subscribed_apps",
        params={
            "access_token": page_token,
            "subscribed_fields": "feed,messages"
        },
        timeout=10
    )
    data = response.json()
    if response.status_code != 200:
        return False, data
    return bool(data.get("success")), data


def get_facebook_user(
    user_token: str
) -> tuple[FacebookData | None, FacebookData]:
    url = f"{GRAPH_URL}/me"
    res = requests.get(url, params={
        "access_token": user_token,
        "fields": "id,name"
    }, timeout=10)
    data = res.json()
    if res.status_code != 200:
        return None, data
    return data, data


def send_private_reply(comment_id: str, text: str) -> tuple[bool, FacebookData]:
    token = os.getenv("PAGE_ACCESS_TOKEN")
    url = f"{GRAPH_URL}/me/messages"
    payload = {
        "recipient": {"comment_id": comment_id},
        "message": {"text": text}
    }
    res = requests.post(url, params={"access_token": token}, json=payload, timeout=10)
    return res.status_code == 200, res.json()


def send_public_comment_reply(comment_id: str, text: str) -> tuple[bool, FacebookData]:
    if not text.strip():
        return False, {"skipped": "No public reply configured"}
    token = os.getenv("PAGE_ACCESS_TOKEN")
    url = f"{GRAPH_URL}/{comment_id}/comments"
    res = requests.post(url, params={"access_token": token}, json={"message": text}, timeout=10)
    return res.status_code == 200, res.json()


def send_messenger_reply(psid: str, text: str) -> tuple[bool, FacebookData]:
    token = os.getenv("PAGE_ACCESS_TOKEN")
    url = f"{GRAPH_URL}/me/messages"
    payload = {
        "recipient": {"id": psid},
        "messaging_type": "RESPONSE",
        "message": {"text": text}
    }
    res = requests.post(url, params={"access_token": token}, json=payload, timeout=10)
    return res.status_code == 200, res.json()
