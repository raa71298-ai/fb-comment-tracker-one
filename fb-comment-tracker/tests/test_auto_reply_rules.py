import importlib
import logging
import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import Mock, call, patch

import database
import facebook_api


class AutoReplyRuleTests(unittest.TestCase):
    def setUp(self):
        self.original_db_name = database.DB_NAME
        self.temp_dir = tempfile.TemporaryDirectory()
        database.DB_NAME = str(Path(self.temp_dir.name) / "test_tracker.db")
        database.init_db()
        self.app_module = importlib.import_module("app")
        self.original_tracker_password = self.app_module.TRACKER_PASSWORD
        self.app_module.TRACKER_PASSWORD = ""

    def select_post(self, post_id="post-1"):
        database.save_page_posts([{
            "id": post_id,
            "message": "Test post",
            "created_time": "2026-01-01T00:00:00+0000",
            "permalink_url": ""
        }])
        database.set_selected_page_posts([post_id])

    def tearDown(self):
        self.app_module.TRACKER_PASSWORD = self.original_tracker_password
        database.DB_NAME = self.original_db_name
        self.temp_dir.cleanup()

    def test_rules_persist_and_can_be_updated_disabled_and_deleted(self):
        self.assertTrue(database.save_auto_reply_rule("price, booking", "Hi {name}", True))
        rule = database.get_auto_reply_rules()[0]

        self.assertEqual(rule["keywords"], "price, booking")
        self.assertTrue(database.save_auto_reply_rule("cost", "Hello", False, rule["id"]))
        updated_rule = database.get_auto_reply_rules()[0]
        self.assertEqual(updated_rule["keywords"], "cost")
        self.assertEqual(updated_rule["reply_text"], "Hello")
        self.assertEqual(updated_rule["enabled"], 0)

        self.assertTrue(database.set_auto_reply_rule_enabled(rule["id"], True))
        self.assertEqual(database.get_auto_reply_rules()[0]["enabled"], 1)
        self.assertTrue(database.delete_auto_reply_rule(rule["id"]))
        self.assertEqual(database.get_auto_reply_rules(), [])

    def test_matching_is_case_insensitive_skips_disabled_and_uses_first_match(self):
        rules = [
            {"id": 1, "keywords": "price", "reply_text": "disabled", "enabled": 0},
            {"id": 2, "keywords": "booking, PRICE", "reply_text": "first", "enabled": 1},
            {"id": 3, "keywords": "price", "reply_text": "second", "enabled": 1}
        ]

        matched = database.match_auto_reply_rule("How Much is the PRICE?", rules)

        self.assertEqual(matched[0]["reply_text"], "first")
        self.assertEqual(matched[1], "PRICE")
        self.assertIsNone(database.match_auto_reply_rule("unrelated comment", rules))
        self.assertIsNone(database.match_auto_reply_rule("price", []))

    def test_dashboard_rule_form_saves_only_with_csrf_token(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        self.assertEqual(
            client.post("/auto-replies/save", data={
                "keywords": "price",
                "reply_text": "Hello"
            }).status_code,
            403
        )

        client.get("/dashboard")
        with client.session_transaction() as session:
            csrf_token = session["form_csrf_token"]
        response = client.post("/auto-replies/save", data={
            "csrf_token": csrf_token,
            "keywords": "price, PRICE, booking",
            "reply_text": "Hi {name}",
            "enabled": "on"
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(database.get_auto_reply_rules()[0]["keywords"], "price,booking")

    def test_tracker_password_protects_dashboard_and_supports_logout(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "TRACKER_PASSWORD", "long-test-password-2026"):
            self.assertEqual(client.get("/").status_code, 302)
            login_page = client.get("/login")
            self.assertEqual(login_page.status_code, 200)
            with client.session_transaction() as browser_session:
                csrf_token = browser_session["form_csrf_token"]

            rejected = client.post("/login", data={
                "csrf_token": csrf_token,
                "password": "wrong"
            })
            self.assertEqual(rejected.status_code, 401)

            accepted = client.post("/login", data={
                "csrf_token": csrf_token,
                "password": "long-test-password-2026"
            })
            self.assertEqual(accepted.status_code, 302)
            self.assertEqual(client.get("/").status_code, 200)

            logged_out = client.post("/logout", data={"csrf_token": csrf_token})
            self.assertEqual(logged_out.status_code, 302)
            self.assertEqual(client.get("/").status_code, 302)

    def test_healthcheck_is_available_without_tracker_login(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "TRACKER_PASSWORD", "long-test-password-2026"):
            response = client.get("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"status": "ok"})

    def test_public_webhook_rejects_missing_secrets(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "TRACKER_PASSWORD", "long-test-password-2026"):
            with patch.object(app_module, "VERIFY_TOKEN", None):
                verify_response = client.get(
                    "/webhook?hub.mode=subscribe&hub.challenge=test-challenge"
                )
            with patch.object(app_module, "APP_SECRET", ""):
                event_response = client.post("/webhook", json={"object": "page"})

        self.assertEqual(verify_response.status_code, 403)
        self.assertEqual(event_response.status_code, 403)

    def test_webhook_verify_token_is_redacted_from_access_logs(self):
        app_module = importlib.import_module("app")
        record = logging.LogRecord(
            "werkzeug",
            logging.INFO,
            __file__,
            1,
            "GET /webhook?hub.verify_token=do-not-log HTTP/1.1",
            (),
            None
        )

        app_module.OAuthCallbackLogFilter().filter(record)

        self.assertNotIn("do-not-log", record.getMessage())
        self.assertIn("/webhook?[REDACTED]", record.getMessage())

    def test_selected_posts_persist_and_can_be_cleared(self):
        database.save_page_posts([
            {"id": "post-1", "message": "First"},
            {"id": "post-2", "message": "Second"}
        ])
        database.set_selected_page_posts(["post-1", "post-2"])
        database.save_page_posts([{"id": "post-1", "message": "Updated first"}])

        posts = database.get_cached_page_posts()
        self.assertEqual({post["post_id"] for post in posts if post["selected"]}, {"post-1", "post-2"})
        self.assertEqual(next(post for post in posts if post["post_id"] == "post-1")["message"], "Updated first")

        database.set_selected_page_posts([])
        self.assertEqual(database.get_selected_page_post_ids(), set())

    def test_selection_route_saves_only_known_posts_with_csrf(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        database.save_page_posts([
            {"id": "post-1", "message": "First"},
            {"id": "post-2", "message": "Second"}
        ])
        client.get("/dashboard")
        with client.session_transaction() as session:
            csrf_token = session["form_csrf_token"]

        response = client.post("/posts/select", data={
            "csrf_token": csrf_token,
            "post_ids": ["post-1", "unknown-post"]
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(database.get_selected_page_post_ids(), {"post-1"})

    def test_refresh_posts_caches_page_posts(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        client.get("/dashboard")
        with client.session_transaction() as session:
            csrf_token = session["form_csrf_token"]
        facebook_posts = [{
            "id": "post-1",
            "message": "Latest post",
            "created_time": "2026-01-01T00:00:00+0000",
            "permalink_url": "https://facebook.com/post-1"
        }]

        with patch.dict(os.environ, {"PAGE_ID": "page-1", "PAGE_ACCESS_TOKEN": "test-token"}):
            with patch.object(app_module, "get_facebook_page_posts", return_value=(facebook_posts, {})) as fetch_posts:
                response = client.post("/posts/refresh", data={"csrf_token": csrf_token})

        self.assertEqual(response.status_code, 302)
        fetch_posts.assert_called_once_with("page-1", "test-token")
        self.assertEqual(database.get_cached_page_posts()[0]["message"], "Latest post")

    def test_comment_sync_automatically_replies_to_imported_comments_once(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        self.select_post("123456_789")
        database.save_auto_reply_rule("how much", "Hi {name}", True)
        database.save_comment(
            "comment-imported",
            "123456_789",
            "user-1",
            "Test User",
            "How much?",
            "NONE",
            False,
            False,
            "Imported (not auto-replied)"
        )
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]
        facebook_comments = [{
            "id": "comment-imported",
            "message": "How much?",
            "from": {"id": "user-1", "name": "Test User"}
        }, {
            "id": "comment-new",
            "message": "How much?",
            "from": {"id": "user-2", "name": "New User"}
        }, {
            "id": "comment-unmatched",
            "message": "Something else",
            "from": {"id": "user-3", "name": "Other User"}
        }, {
            "id": "comment-page",
            "message": "How much?",
            "from": {"id": "123456", "name": "Page"}
        }]

        with patch.dict(os.environ, {
            "PAGE_ID": "123456",
            "PAGE_ACCESS_TOKEN": "test-token",
            "PRIVATE_DM_TEXT": "",
            "PUBLIC_REPLY_TEXT": ""
        }):
            with patch.object(app_module, "META_APP_ID", "test-app-id"):
                with patch.object(app_module, "APP_SECRET", "test-app-secret"):
                    with patch.object(
                        app_module,
                        "get_facebook_token_permissions",
                        return_value=({"pages_manage_engagement"}, {})
                    ):
                        with patch.object(
                            app_module,
                            "get_facebook_post_comments",
                            return_value=(facebook_comments, {})
                        ) as fetch_comments:
                            with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
                                with patch.object(
                                    app_module,
                                    "send_private_reply",
                                    return_value=(True, {})
                                ) as send_private:
                                    response = client.post("/comments/sync", data={"csrf_token": csrf_token})
                                    repeat_response = client.post("/comments/sync", data={"csrf_token": csrf_token})

        self.assertTrue(response.location.endswith("?comments=synced"))
        self.assertTrue(repeat_response.location.endswith("?comments=no_new_comments"))
        self.assertEqual(fetch_comments.call_count, 2)
        send_public.assert_not_called()
        self.assertEqual(send_private.call_args_list, [
            call("comment-imported", "Hi Test User"),
            call("comment-new", "Hi New User")
        ])
        comments, _, _ = database.get_dashboard_data()
        comment_statuses = {comment["comment_id"]: comment["status_note"] for comment in comments}
        self.assertEqual(comment_statuses["comment-imported"], "Private DM sent")
        self.assertEqual(comment_statuses["comment-new"], "Private DM sent")
        self.assertEqual(comment_statuses["comment-unmatched"], "Skipped (no reply text configured)")
        comment_dm_statuses = {comment["comment_id"]: comment["dm_sent"] for comment in comments}
        self.assertEqual(comment_dm_statuses["comment-imported"], 1)
        self.assertEqual(comment_dm_statuses["comment-new"], 1)
        self.assertNotIn("comment-page", comment_statuses)

    def test_dashboard_shows_pending_imports_without_manual_reply_button(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_comment(
            "comment-imported",
            "post-1",
            "user-1",
            "Jamie",
            "Unmatched comment",
            "NONE",
            False,
            False,
            "Imported (not auto-replied)"
        )
        client = app_module.app.test_client()

        with patch.dict(os.environ, {
            "PAGE_ID": "page-1",
            "PAGE_ACCESS_TOKEN": "test-token"
        }):
            response = client.get("/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"<code>Pending</code>", response.data)
        self.assertNotIn(b"Attempt pending replies", response.data)
        self.assertIn(b'aria-label="Hide Comments"', response.data)
        self.assertIn(b'aria-label="Show Messenger"', response.data)

    def test_dashboard_paginates_all_stored_comments_and_chat_messages(self):
        app_module = importlib.import_module("app")
        for index in range(30):
            database.save_comment(
                f"comment-{index:02}",
                "post-1",
                f"user-{index}",
                f"User {index}",
                f"Comment {index}",
                "NONE",
                False,
                False,
                "Tracked"
            )
            database.log_chat_message(
                f"sender-{index}",
                "INCOMING",
                f"Message {index}"
            )

        first_comments, first_chats, _ = database.get_dashboard_data(page_size=25)
        second_comments, second_chats, _ = database.get_dashboard_data(
            comments_page=2,
            chats_page=2,
            page_size=25
        )
        self.assertEqual((len(first_comments), len(second_comments)), (25, 5))
        self.assertEqual((len(first_chats), len(second_chats)), (25, 5))
        self.assertEqual(
            {row["comment_id"] for row in first_comments + second_comments},
            {f"comment-{index:02}" for index in range(30)}
        )
        self.assertEqual(
            {row["id"] for row in first_chats + second_chats},
            {row["id"] for row in database.get_dashboard_data(page_size=50)[1]}
        )

        response = app_module.app.test_client().get("/?comments_page=2&chats_page=2")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.count(b'<option value="2" selected>2</option>'), 2)

    def test_dashboard_counts_unique_incoming_messenger_users(self):
        database.log_chat_message("customer-1", "INCOMING", "First message")
        database.log_chat_message("customer-1", "INCOMING", "Follow-up")
        database.log_chat_message("customer-2", "INCOMING", "Hello")
        database.log_chat_message("outgoing-only", "OUTGOING", "Reply")
        database.log_chat_message("", "INCOMING", "Missing sender")

        _, _, stats = database.get_dashboard_data()

        self.assertEqual(stats["active_chats"], 2)

    def test_dashboard_updates_endpoint_returns_latest_activity(self):
        app_module = importlib.import_module("app")
        database.save_comment(
            "comment-live",
            "post-1",
            "customer-1",
            "Customer",
            "New comment",
            "NONE",
            False,
            False,
            "Tracked"
        )
        database.log_chat_message("customer-1", "INCOMING", "New message")

        response = app_module.app.test_client().get("/api/dashboard-updates")
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["stats"]["total_comments"], 1)
        self.assertEqual(payload["stats"]["active_chats"], 1)
        self.assertEqual(payload["comments"][0]["comment_id"], "comment-live")
        self.assertEqual(payload["chats"][0]["message_text"], "New message")

    def test_messenger_sends_welcome_reply_only_on_first_inbound_message(self):
        app_module = importlib.import_module("app")
        event = {
            "sender": {"id": "customer-1"},
            "message": {"text": "Hi"}
        }

        with patch.object(
            app_module,
            "send_messenger_reply",
            return_value=(True, {})
        ) as send_reply:
            app_module.handle_incoming_chat(event)
            app_module.handle_incoming_chat({
                "sender": {"id": "customer-1"},
                "message": {"text": "I have another question"}
            })

        send_reply.assert_called_once_with(
            "customer-1",
            "Thanks for messaging us! A team member will assist you shortly."
        )
        chats = database.get_dashboard_data()[1]
        self.assertEqual(
            sum(chat["direction"] == "INCOMING" for chat in chats),
            2
        )
        self.assertEqual(
            sum(chat["direction"] == "OUTGOING" for chat in chats),
            1
        )
        self.assertEqual(database.get_dashboard_data()[2]["active_chats"], 1)

    def test_messenger_contact_sync_backfills_page_conversation_users(self):
        app_module = importlib.import_module("app")
        conversations = [
            {
                "id": "conversation-1",
                "participants": {"data": [
                    {"id": "page-1"},
                    {"id": "customer-1"}
                ]}
            },
            {
                "id": "conversation-2",
                "participants": {"data": [
                    {"id": "page-1"},
                    {"id": "customer-1"},
                    {"id": "customer-2"}
                ]}
            }
        ]
        conversation_messages = [
            [
                {
                    "id": "message-in-1",
                    "message": "Hello",
                    "from": {"id": "customer-1"},
                    "created_time": "2026-12-01T10:00:00+0000"
                },
                {
                    "id": "message-out-1",
                    "message": "Welcome",
                    "from": {"id": "page-1"},
                    "created_time": "2026-12-01T10:01:00+0000"
                }
            ],
            [{
                "id": "message-in-2",
                "message": "Need help",
                "from": {"id": "customer-2"},
                "created_time": "2026-12-02T10:00:00+0000"
            }]
        ]

        with patch.dict(os.environ, {
            "PAGE_ID": "page-1",
            "PAGE_ACCESS_TOKEN": "test-token"
        }):
            with patch.object(
                app_module,
                "get_facebook_messenger_conversations",
                return_value=(conversations, {})
            ) as fetch_conversations:
                with patch.object(
                    app_module,
                    "get_facebook_messenger_messages",
                    side_effect=[
                        (conversation_messages[0], {}),
                        (conversation_messages[1], {})
                    ]
                ) as fetch_messages:
                    status, users_added, messages_added = app_module._sync_messenger_users()

        self.assertEqual((status, users_added, messages_added), ("synced", 2, 3))
        fetch_conversations.assert_called_once_with("page-1", "test-token")
        self.assertEqual(fetch_messages.call_args_list, [
            call("conversation-1", "test-token"),
            call("conversation-2", "test-token")
        ])
        self.assertEqual(database.get_dashboard_data()[2]["active_chats"], 2)
        chats = database.get_dashboard_data()[1]
        self.assertEqual(len(chats), 3)
        self.assertEqual({chat["direction"] for chat in chats}, {"INCOMING", "OUTGOING"})
        self.assertTrue(all(chat["created_at"].endswith("UTC") for chat in chats))
        self.assertFalse(database.log_incoming_chat_if_first(
            "customer-1",
            "Hello",
            "message-in-1"
        ))
        self.assertEqual(len(database.get_dashboard_data()[1]), 3)

    def test_new_webhook_replies_to_previously_imported_comment_once(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_auto_reply_rule("price", "Public price reply for {name}", True)
        database.save_comment(
            "comment-imported",
            "post-1",
            "user-1",
            "Jamie",
            "What is the price?",
            "NONE",
            False,
            False,
            "Imported (not auto-replied)"
        )
        event = {
            "comment_id": "comment-imported",
            "post_id": "post-1",
            "from": {"id": "user-1", "name": "Jamie"},
            "message": "What is the price?"
        }

        with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
            with patch.object(
                app_module,
                "send_private_reply",
                return_value=(True, {})
            ) as send_private:
                app_module.handle_new_comment(event)
                app_module.handle_new_comment(event)

        send_public.assert_not_called()
        send_private.assert_called_once_with(
            "comment-imported",
            "Public price reply for Jamie"
        )
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(
            comments[0]["status_note"],
            "Private DM sent"
        )
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 1)

    def test_imported_comments_remain_pending_without_reply_permission(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_comment(
            "comment-imported",
            "post-1",
            "user-1",
            "Jamie",
            "Unmatched comment",
            "NONE",
            False,
            False,
            "Imported (not auto-replied)"
        )

        with patch.dict(os.environ, {
            "PAGE_ID": "page-1",
            "PAGE_ACCESS_TOKEN": "test-token"
        }):
            with patch.object(app_module, "META_APP_ID", "test-app-id"):
                with patch.object(app_module, "APP_SECRET", "test-app-secret"):
                    with patch.object(
                        app_module,
                        "get_facebook_token_permissions",
                        return_value=({"pages_read_engagement"}, {})
                    ):
                        with patch.object(
                            app_module,
                            "get_facebook_post_comments",
                            return_value=([], {})
                        ):
                            with patch.object(app_module, "send_private_reply") as send_private:
                                self.assertEqual(app_module._sync_selected_post_comments(), "no_new_comments")

        send_private.assert_not_called()
        comment = database.get_dashboard_data()[0][0]
        self.assertEqual(comment["matched_keyword"], "NONE")
        self.assertEqual(comment["status_note"], "Imported (not auto-replied)")

    def test_facebook_token_permissions_uses_app_debug_endpoint(self):
        response = Mock(
            status_code=200,
            json=Mock(return_value={
                "data": {
                    "app_id": "test-app-id",
                    "is_valid": True,
                    "scopes": ["pages_manage_engagement"]
                }
            })
        )

        with patch.object(facebook_api.requests, "get", return_value=response) as get:
            permissions, _ = facebook_api.get_facebook_token_permissions(
                "page-token",
                "test-app-id",
                "test-app-secret"
            )

        self.assertEqual(permissions, {"pages_manage_engagement"})
        get.assert_called_once_with(
            f"{facebook_api.GRAPH_URL}/debug_token",
            params={
                "input_token": "page-token",
                "access_token": "test-app-id|test-app-secret"
            },
            timeout=10
        )

    def test_automatic_comment_sync_worker_runs_immediately_then_every_minute(self):
        app_module = importlib.import_module("app")
        stop_event = Mock()
        stop_event.wait.side_effect = [False, True]

        with patch.object(
            app_module,
            "_sync_selected_post_comments",
            return_value="synced"
        ) as sync_comments:
            app_module._automatic_comment_sync_worker(stop_event)

        self.assertEqual(stop_event.wait.call_args_list, [call(60), call(60)])
        self.assertEqual(sync_comments.call_count, 2)

    def test_comment_sync_reports_posts_graph_api_cannot_access(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        self.select_post("123456_789")
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]

        with patch.dict(os.environ, {
            "PAGE_ID": "123456",
            "PAGE_ACCESS_TOKEN": "test-token"
        }):
            with patch.object(
                app_module,
                "get_facebook_post_comments",
                return_value=(None, {"error": {"code": 100, "message": "Unavailable"}})
            ):
                response = client.post("/comments/sync", data={"csrf_token": csrf_token})

        self.assertTrue(response.location.endswith("?comments=post_unavailable"))

    def test_comment_sync_reports_expired_page_token(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        self.select_post("123456_789")
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]

        with patch.dict(os.environ, {
            "PAGE_ID": "123456",
            "PAGE_ACCESS_TOKEN": "expired-token"
        }):
            with patch.object(
                app_module,
                "get_facebook_post_comments",
                return_value=(None, {"error": {"code": 190, "message": "Session expired"}})
            ):
                response = client.post("/comments/sync", data={"csrf_token": csrf_token})

        self.assertTrue(response.location.endswith("?comments=token_expired"))

    def test_page_post_fetch_uses_feed_and_returns_only_published_posts(self):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"data": [
            {"id": "published", "is_published": True},
            {"id": "draft", "is_published": False}
        ]}

        with patch.object(facebook_api.requests, "get", return_value=response) as get:
            posts, _ = facebook_api.get_facebook_page_posts("page-1", "test-token")

        self.assertEqual([post["id"] for post in posts], ["published"])
        url, = get.call_args.args
        self.assertTrue(url.endswith("/page-1/feed"))
        self.assertEqual(get.call_args.kwargs["params"]["access_token"], "test-token")

    def test_messenger_conversation_fetch_follows_cursor_pages(self):
        first_page = Mock(status_code=200)
        first_page.json.return_value = {
            "data": [{"id": "conversation-1"}],
            "paging": {"cursors": {"after": "next-cursor"}}
        }
        second_page = Mock(status_code=200)
        second_page.json.return_value = {"data": [{"id": "conversation-2"}]}

        with patch.object(
            facebook_api.requests,
            "get",
            side_effect=[first_page, second_page]
        ) as get:
            conversations, _ = facebook_api.get_facebook_messenger_conversations(
                "page-1",
                "test-token"
            )

        self.assertEqual(
            [conversation["id"] for conversation in conversations],
            ["conversation-1", "conversation-2"]
        )
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["params"]["platform"], "messenger")
        self.assertEqual(get.call_args_list[1].kwargs["params"]["after"], "next-cursor")

    def test_messenger_message_fetch_follows_cursor_pages(self):
        first_page = Mock(status_code=200)
        first_page.json.return_value = {
            "data": [{"id": "message-1"}],
            "paging": {"cursors": {"after": "next-cursor"}}
        }
        second_page = Mock(status_code=200)
        second_page.json.return_value = {"data": [{"id": "message-2"}]}

        with patch.object(
            facebook_api.requests,
            "get",
            side_effect=[first_page, second_page]
        ) as get:
            messages, _ = facebook_api.get_facebook_messenger_messages(
                "conversation-1",
                "test-token"
            )

        self.assertEqual(
            [message["id"] for message in messages],
            ["message-1", "message-2"]
        )
        self.assertEqual(get.call_args_list[1].kwargs["params"]["after"], "next-cursor")

    def test_fetch_post_comments_uses_comment_edge(self):
        response = Mock(status_code=200)
        response.json.return_value = {"data": [{"id": "comment-1", "message": "Hello"}]}

        with patch.object(facebook_api.requests, "get", return_value=response) as get:
            comments, _ = facebook_api.get_facebook_post_comments("123456_789", "test-token")

        self.assertEqual(comments[0]["id"], "comment-1")
        url, = get.call_args.args
        self.assertTrue(url.endswith("/123456_789/comments"))
        self.assertEqual(get.call_args.kwargs["params"]["access_token"], "test-token")

    def test_fetch_post_comments_falls_back_to_reel_id(self):
        not_found = Mock(status_code=400)
        not_found.json.return_value = {"error": {"code": 100}}
        found = Mock(status_code=200)
        found.json.return_value = {"data": [{"id": "comment-1", "message": "Hello"}]}

        with patch.object(facebook_api.requests, "get", side_effect=[not_found, found]) as get:
            comments, _ = facebook_api.get_facebook_post_comments(
                "123456_1498618559076685",
                "test-token"
            )

        self.assertEqual(comments[0]["id"], "comment-1")
        requested_urls = [call.args[0] for call in get.call_args_list]
        self.assertTrue(requested_urls[0].endswith("/123456_1498618559076685/comments"))
        self.assertTrue(requested_urls[1].endswith("/1498618559076685/comments"))

    def test_page_webhook_subscription_requests_feed_and_messages(self):
        response = Mock(status_code=200)
        response.json.return_value = {"success": True}

        with patch.object(facebook_api.requests, "post", return_value=response) as post:
            subscribed, result = facebook_api.subscribe_page_to_webhooks("123456", "test-token")

        self.assertTrue(subscribed)
        self.assertEqual(result, {"success": True})
        url, = post.call_args.args
        self.assertTrue(url.endswith("/123456/subscribed_apps"))
        self.assertEqual(post.call_args.kwargs["params"]["subscribed_fields"], "feed,messages")

    def test_parse_facebook_post_link_supports_common_permalink_formats(self):
        self.assertEqual(
            facebook_api.parse_facebook_post_link(
                "https://www.facebook.com/dylong/posts/789",
                "123456"
            ),
            "123456_789"
        )
        self.assertEqual(
            facebook_api.parse_facebook_post_link(
                "https://www.facebook.com/reel/1498618559076685/",
                "123456"
            ),
            "123456_1498618559076685"
        )

    def test_resolve_facebook_share_video_link_to_reel_permalink(self):
        response = Mock(status_code=302, headers={
            "Location": "https://www.facebook.com/reel/1498618559076685/"
        })

        with patch.object(facebook_api.requests, "get", return_value=response) as get:
            resolved = facebook_api.resolve_facebook_share_link(
                "https://www.facebook.com/share/v/1KLup8XQ5N/"
            )

        self.assertEqual(resolved, "https://www.facebook.com/reel/1498618559076685/")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(
            facebook_api.parse_facebook_post_link(
                "https://www.facebook.com/permalink.php?story_fbid=789&id=123456",
                "123456"
            ),
            "123456_789"
        )

    def test_parse_facebook_post_link_rejects_other_pages_and_non_facebook_urls(self):
        with self.assertRaises(ValueError):
            facebook_api.parse_facebook_post_link(
                "https://www.facebook.com/999/posts/789",
                "123456"
            )
        with self.assertRaises(ValueError):
            facebook_api.parse_facebook_post_link(
                "https://example.com/123/posts/789",
                "123456"
            )

    def test_add_post_link_caches_it_for_selection(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]

        with patch.dict(os.environ, {"PAGE_ID": "123456"}):
            response = client.post("/posts/add-link", data={
                "csrf_token": csrf_token,
                "post_url": "https://www.facebook.com/dylong/posts/789"
            })

        self.assertTrue(response.location.endswith("?posts=link_added"))
        post = database.get_cached_page_posts()[0]
        self.assertEqual(post["post_id"], "123456_789")
        self.assertEqual(post["permalink_url"], "https://www.facebook.com/dylong/posts/789")

    def test_add_share_video_link_resolves_and_adds_reel(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]

        with patch.dict(os.environ, {"PAGE_ID": "123456"}):
            with patch.object(
                app_module,
                "resolve_facebook_share_link",
                return_value="https://www.facebook.com/reel/1498618559076685/"
            ):
                response = client.post("/posts/add-link", data={
                    "csrf_token": csrf_token,
                    "post_url": "https://www.facebook.com/share/v/1KLup8XQ5N/"
                })

        self.assertTrue(response.location.endswith("?posts=link_added"))
        post = database.get_cached_page_posts()[0]
        self.assertEqual(post["post_id"], "123456_1498618559076685")
        self.assertEqual(post["permalink_url"], "https://www.facebook.com/reel/1498618559076685/")

    def test_facebook_login_uses_business_login_config_without_scope(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", "config-123"):
                    response = client.get("/auth/facebook")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.location).hostname, "www.facebook.com")
        query = parse_qs(urlparse(response.location).query)
        self.assertEqual(query["config_id"], ["config-123"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertNotIn("scope", query)

    def test_facebook_login_uses_https_callback_url(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", "config-123"):
                    response = client.get(
                        "/auth/facebook/select-page",
                        base_url="http://tracker.example"
                    )

        query = parse_qs(urlparse(response.location).query)
        self.assertEqual(
            query["redirect_uri"],
            ["https://tracker.example/auth/facebook/callback"]
        )

    def test_facebook_login_uses_http_callback_for_loopback_addresses(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", "config-123"):
                    for host in ("localhost", "127.0.0.1", "[::1]"):
                        response = client.get(
                            "/auth/facebook/select-page",
                            base_url=f"http://{host}:5000"
                        )
                        query = parse_qs(urlparse(response.location).query)

                        self.assertEqual(
                            query["redirect_uri"],
                            [f"http://{host}:5000/auth/facebook/callback"]
                        )

    def test_oauth_configuration_log_reports_presence_without_values(self):
        app_module = importlib.import_module("app")

        with patch.object(app_module, "META_APP_ID", "private-app-id"):
            with patch.object(app_module, "APP_SECRET", "private-app-secret"):
                with self.assertLogs(app_module.app.logger, level="INFO") as captured:
                    app_module._log_oauth_configuration()

        log_output = "\n".join(captured.output)
        self.assertIn("META_APP_ID_loaded=True", log_output)
        self.assertIn("APP_SECRET_loaded=True", log_output)
        self.assertNotIn("private-app-id", log_output)
        self.assertNotIn("private-app-secret", log_output)

    def test_werkzeug_callback_logs_redact_query_parameters(self):
        app_module = importlib.import_module("app")
        record = logging.LogRecord(
            "werkzeug",
            logging.INFO,
            __file__,
            1,
            '"GET /auth/facebook/callback?code=private-code&state=private-state HTTP/1.1" 302 -',
            (),
            None
        )

        self.assertTrue(app_module.OAuthCallbackLogFilter().filter(record))
        self.assertIn("/auth/facebook/callback?[REDACTED]", record.getMessage())
        self.assertNotIn("private-code", record.getMessage())
        self.assertNotIn("private-state", record.getMessage())

    def test_dashboard_shows_facebook_sign_in_button_when_page_is_connected(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.dict(os.environ, {
            "PAGE_ID": "page-1",
            "PAGE_ACCESS_TOKEN": "test-token",
            "FACEBOOK_PAGE_NAME": "Test Page"
        }):
            response = client.get("/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Connected: Test Page", response.data)
        self.assertIn(b'href="/auth/facebook"', response.data)
        self.assertIn(b"Sign in with Facebook", response.data)
        self.assertIn(b'href="/auth/facebook/select-page"', response.data)
        self.assertIn(b"Select Page", response.data)

    def test_facebook_login_starts_basic_sign_in_without_business_config(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", ""):
                    response = client.get("/auth/facebook")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.location).hostname, "www.facebook.com")
        query = parse_qs(urlparse(response.location).query)
        self.assertEqual(query["client_id"], ["123456"])
        self.assertEqual(query["scope"], ["public_profile"])
        self.assertNotIn("config_id", query)

    def test_basic_facebook_callback_signs_in_account_without_page_access(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        token_response = Mock(status_code=200)
        token_response.json.return_value = {"access_token": "short-token"}

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(
                    app_module.requests, "get", return_value=token_response
                ) as token_request:
                    with patch.object(
                        app_module,
                        "get_long_lived_user_token",
                        return_value=("long-token", {})
                    ) as long_token_exchange:
                        with patch.object(app_module, "get_facebook_user", return_value=(
                            {"id": "user-1", "name": "Test User"}, {}
                        )):
                            with client.session_transaction() as browser_session:
                                browser_session["facebook_oauth_state"] = "test-state"
                                browser_session["facebook_oauth_mode"] = "basic"
                            response = client.get(
                                "/auth/facebook/callback?state=test-state&code=test-code",
                                base_url="http://localhost:5000"
                            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("?facebook=basic_connected"))
        self.assertEqual(token_request.call_args.kwargs["params"], {
            "client_id": "123456",
            "redirect_uri": "http://localhost:5000/auth/facebook/callback",
            "client_secret": "test-secret",
            "code": "test-code"
        })
        long_token_exchange.assert_called_once_with("123456", "test-secret", "short-token")
        with patch.dict(os.environ, {"PAGE_ID": "", "PAGE_ACCESS_TOKEN": ""}):
            dashboard = client.get("/dashboard")
        self.assertIn(b"Signed in: Test User", dashboard.data)

    def test_select_page_login_requires_business_login_configuration(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", ""):
                    response = client.get("/auth/facebook/select-page")

        self.assertTrue(response.location.endswith("?facebook=business_login_required"))

    def test_select_page_login_uses_business_login_configuration(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module, "META_LOGIN_CONFIG_ID", "config-123"):
                    response = client.get("/auth/facebook/select-page")

        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response.location).query)
        self.assertEqual(query["config_id"], ["config-123"])
        self.assertNotIn("scope", query)
        with client.session_transaction() as browser_session:
            self.assertEqual(browser_session["facebook_oauth_purpose"], "page_selection")

    def test_business_login_page_selection_connects_only_chosen_page(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        token_response = Mock(status_code=200)
        token_response.json.return_value = {"access_token": "short-user-token"}
        pages = [
            {"id": "page-1", "name": "First Page", "access_token": "first-page-token"},
            {"id": "page-2", "name": "Second Page", "access_token": "second-page-token"}
        ]

        with patch.object(app_module, "META_APP_ID", "123456"):
            with patch.object(app_module, "APP_SECRET", "test-secret"):
                with patch.object(app_module.requests, "get", return_value=token_response):
                    with patch.object(
                        app_module,
                        "get_long_lived_user_token",
                        return_value=("long-user-token", {})
                    ):
                        with patch.object(app_module, "get_facebook_pages", return_value=(pages, {})):
                            with client.session_transaction() as browser_session:
                                browser_session["facebook_oauth_state"] = "test-state"
                                browser_session["facebook_oauth_mode"] = "business"
                                browser_session["facebook_oauth_purpose"] = "page_selection"
                            callback = client.get(
                                "/auth/facebook/callback?state=test-state&code=test-code"
                            )

        self.assertTrue(callback.location.endswith("?facebook=choose_page"))
        with client.session_transaction() as browser_session:
            selection_id = browser_session["pending_page_selection_id"]
        dashboard = client.get("/dashboard")
        self.assertIn(b"First Page", dashboard.data)
        self.assertIn(b"Second Page", dashboard.data)
        self.assertNotIn(b"first-page-token", dashboard.data)
        self.assertNotIn(b"second-page-token", dashboard.data)
        with client.session_transaction() as browser_session:
            csrf_token = browser_session["form_csrf_token"]

        database.save_page_posts([{"id": "old-page-post", "message": "Old Page post"}])
        database.set_selected_page_posts(["old-page-post"])
        with patch.dict(os.environ, {
            "PAGE_ID": "old-page",
            "PAGE_ACCESS_TOKEN": "old-page-token",
            "FACEBOOK_PAGE_NAME": "Old Page"
        }):
            with patch.object(app_module, "set_key", return_value=(True, "", "")) as save_env:
                with patch.object(
                    app_module,
                    "subscribe_page_to_webhooks",
                    return_value=(True, {})
                ):
                    response = client.post("/auth/facebook/select-page", data={
                        "csrf_token": csrf_token,
                        "page_id": "page-2"
                    })

            self.assertEqual(os.environ["PAGE_ID"], "page-2")
            self.assertEqual(os.environ["PAGE_ACCESS_TOKEN"], "second-page-token")
            self.assertEqual(os.environ["FACEBOOK_PAGE_NAME"], "Second Page")

        self.assertTrue(response.location.endswith("?facebook=page_selected"))
        saved_values = {call.args[1]: call.args[2] for call in save_env.call_args_list}
        self.assertEqual(saved_values["PAGE_ID"], "page-2")
        self.assertEqual(saved_values["PAGE_ACCESS_TOKEN"], "second-page-token")
        self.assertEqual(database.get_cached_page_posts(), [])
        self.assertEqual(database.get_pending_facebook_pages(selection_id), [])

    def test_page_selection_rejects_page_not_in_pending_choices(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        selection_id = "pending-selection"
        database.save_pending_facebook_pages(selection_id, [{
            "id": "page-1",
            "name": "First Page",
            "access_token": "page-token"
        }])
        client.get("/dashboard")
        with client.session_transaction() as browser_session:
            browser_session["pending_page_selection_id"] = selection_id
            csrf_token = browser_session["form_csrf_token"]

        with patch.object(app_module, "set_key") as save_env:
            response = client.post("/auth/facebook/select-page", data={
                "csrf_token": csrf_token,
                "page_id": "unknown-page"
            })

        self.assertTrue(response.location.endswith("?facebook=page_selection_expired"))
        save_env.assert_not_called()
        self.assertEqual(database.get_pending_facebook_pages(selection_id), [])

    def test_expired_page_selection_returns_to_dashboard_with_status(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["pending_page_selection_id"] = "expired-selection"

        response = client.get("/dashboard?facebook=choose_page")

        self.assertTrue(response.location.endswith("?facebook=page_selection_expired"))
        with client.session_transaction() as browser_session:
            self.assertNotIn("pending_page_selection_id", browser_session)

    def test_webhook_accepts_page_comment_events(self):
        app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        payload = {
            "object": "page",
            "entry": [{
                "changes": [{
                    "field": "feed",
                    "value": {
                        "item": "comment",
                        "verb": "add",
                        "comment_id": "comment-123",
                        "post_id": "123456_789",
                        "from": {"id": "user-1", "name": "Test User"},
                        "message": "Test comment"
                    }
                }]
            }]
        }

        with patch.object(app_module, "verify_signature", return_value=True):
            with patch.object(app_module, "handle_new_comment") as handle_comment:
                response = client.post("/webhook", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"EVENT_RECEIVED")
        handle_comment.assert_called_once_with(payload["entry"][0]["changes"][0]["value"])

    def test_comment_uses_the_matching_rule_reply(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_auto_reply_rule("price,booking", "Welcome, {name}!", True)

        with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
            with patch.object(
                app_module,
                "send_private_reply",
                return_value=(True, {})
            ) as send_private:
                app_module.handle_new_comment({
                    "comment_id": "comment-1",
                    "post_id": "post-1",
                    "from": {"id": "user-1", "name": "Jamie"},
                    "message": "What is the PRICE?"
                })

        send_public.assert_not_called()
        send_private.assert_called_once_with("comment-1", "Welcome, Jamie!")
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["matched_keyword"], "price")
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 1)
        self.assertEqual(
            comments[0]["status_note"],
            "Private DM sent"
        )

    def test_private_dm_failure_preserves_successful_public_reply(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_auto_reply_rule("price", "Welcome, {name}!", True)

        with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
            with patch.object(
                app_module,
                "send_private_reply",
                return_value=(False, {"error": {"message": "Permission denied"}})
            ) as send_private:
                app_module.handle_new_comment({
                    "comment_id": "comment-dm-failed",
                    "post_id": "post-1",
                    "from": {"id": "user-1", "name": "Jamie"},
                    "message": "What is the price?"
                })

        send_public.assert_not_called()
        send_private.assert_called_once_with("comment-dm-failed", "Welcome, Jamie!")
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 0)
        self.assertEqual(
            comments[0]["status_note"],
            "Private DM failed: Permission denied"
        )

    def test_public_request_failure_still_attempts_private_dm(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_auto_reply_rule("price", "Welcome, {name}!", True)

        with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
            with patch.object(
                app_module,
                "send_private_reply",
                return_value=(True, {})
            ) as send_private:
                app_module.handle_new_comment({
                    "comment_id": "comment-public-failed",
                    "post_id": "post-1",
                    "from": {"id": "user-1", "name": "Jamie"},
                    "message": "What is the price?"
                })

        send_public.assert_not_called()
        send_private.assert_called_once_with("comment-public-failed", "Welcome, Jamie!")
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 1)
        self.assertEqual(
            comments[0]["status_note"],
            "Private DM sent"
        )

    def test_public_fallback_reply_works_without_rules_or_keywords(self):
        app_module = importlib.import_module("app")
        self.select_post()
        with patch.dict(os.environ, {
            "TRIGGER_KEYWORDS": "",
            "PRIVATE_DM_TEXT": "Default public reply for {name}",
            "PUBLIC_REPLY_TEXT": ""
        }):
            with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
                with patch.object(
                    app_module,
                    "send_private_reply",
                    return_value=(True, {})
                ) as send_private:
                    app_module.handle_new_comment({
                        "comment_id": "comment-legacy",
                        "post_id": "post-1",
                        "from": {"id": "user-1", "name": "Jamie"},
                        "message": "A comment with no matching keyword"
                    })

        send_public.assert_not_called()
        send_private.assert_called_once_with(
            "comment-legacy",
            "Default public reply for Jamie"
        )
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["matched_keyword"], "ALL")
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 1)
        self.assertEqual(comments[0]["status_note"], "Private DM sent")

    def test_missing_public_reply_text_does_not_fall_back_to_private_dm(self):
        app_module = importlib.import_module("app")
        self.select_post()

        with patch.dict(os.environ, {
            "TRIGGER_KEYWORDS": "price",
            "PRIVATE_DM_TEXT": "Private fallback",
            "PUBLIC_REPLY_TEXT": ""
        }):
            with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
                with patch.object(
                    app_module,
                    "send_private_reply",
                    return_value=(True, {})
                ) as send_private:
                    app_module.handle_new_comment({
                        "comment_id": "comment-no-public-text",
                        "post_id": "post-1",
                        "from": {"id": "user-1", "name": "Jamie"},
                        "message": "What is the price?"
                    })

        send_public.assert_not_called()
        send_private.assert_called_once_with(
            "comment-no-public-text",
            "Private fallback"
        )
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(
            comments[0]["status_note"],
            "Private DM sent"
        )

    def test_existing_rules_fall_back_to_public_message_for_nonmatching_comments(self):
        app_module = importlib.import_module("app")
        self.select_post()
        database.save_auto_reply_rule("booking", "Booking reply", True)

        with patch.dict(os.environ, {
            "TRIGGER_KEYWORDS": "",
            "PRIVATE_DM_TEXT": "Default public reply",
            "PUBLIC_REPLY_TEXT": ""
        }):
            with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
                with patch.object(
                    app_module,
                    "send_private_reply",
                    return_value=(True, {})
                ) as send_private:
                    app_module.handle_new_comment({
                        "comment_id": "comment-no-match",
                        "post_id": "post-1",
                        "from": {"id": "user-1", "name": "Jamie"},
                        "message": "What is the price?"
                    })

        send_public.assert_not_called()
        send_private.assert_called_once_with("comment-no-match", "Default public reply")
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["matched_keyword"], "ALL")
        self.assertEqual(comments[0]["public_reply_sent"], 0)
        self.assertEqual(comments[0]["dm_sent"], 1)
        self.assertEqual(comments[0]["status_note"], "Private DM sent")

    def test_unselected_post_is_tracked_without_sending_replies(self):
        app_module = importlib.import_module("app")
        database.save_page_posts([{"id": "post-1", "message": "Not selected"}])
        database.save_auto_reply_rule("price", "Reply", True)

        with patch.object(app_module, "send_public_comment_reply", create=True) as send_public:
            with patch.object(app_module, "send_private_reply") as send_private:
                app_module.handle_new_comment({
                    "comment_id": "comment-unselected",
                    "post_id": "post-1",
                    "from": {"id": "user-1", "name": "Jamie"},
                    "message": "What is the price?"
                })

        send_public.assert_not_called()
        send_private.assert_not_called()
        comments, _, _ = database.get_dashboard_data()
        self.assertEqual(comments[0]["status_note"], "Skipped (post not selected)")


if __name__ == "__main__":
    unittest.main()
