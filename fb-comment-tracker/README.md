# Facebook Comment-to-Chat Tracking System

A Python (Flask) + SQLite system that captures Facebook Page post comments via Meta Webhooks, posts matching replies publicly under new comments, logs activity in a local database, and displays live stats on a web dashboard. Dashboard comment and Messenger history can be collapsed independently and is paginated across all stored records.

## Folder Structure

```text
fb-comment-tracker/
├── .env.example
├── requirements.txt
├── database.py
├── facebook_api.py
├── app.py
├── wsgi.py
├── render.yaml
├── README.md
└── templates/
    └── dashboard.html
```

## Quick Start

1. Copy `.env.example` to `.env` and fill in your `PAGE_ACCESS_TOKEN`, `PAGE_ID`, `VERIFY_TOKEN`, `APP_SECRET`, `META_APP_ID`, and `META_LOGIN_CONFIG_ID`. The app loads `.env` from the same directory as `app.py` unless `DOTENV_PATH` is set; existing process environment variables take precedence. At startup, it logs whether OAuth settings are loaded and their source, without logging credential values.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Run the server:
   ```bash
   python app.py
   ```
4. For local Meta development, use `http://localhost:5000` or `http://127.0.0.1:5000`; Meta permits loopback OAuth callbacks automatically. If you use an HTTPS tunnel (e.g., `ngrok http 5000`), keep it running and open the dashboard through its public HTTPS URL.
5. In the Meta App Dashboard, configure **Facebook Login for Business** with a User access token configuration and the required Page permissions (`pages_show_list`, `pages_read_engagement`, `pages_read_user_content`, `pages_manage_metadata`, `pages_manage_engagement`, and `pages_messaging`). Put its Configuration ID in `META_LOGIN_CONFIG_ID`. For a tunnel, add `https://YOUR-DOMAIN/auth/facebook/callback` as a valid OAuth redirect URI; then set the public HTTPS Page webhook callback URL to `https://YOUR-DOMAIN/webhook` and subscribe the app to the Page `feed` and `messages` fields.
6. A successful Page Login now subscribes the Page to the app's `feed` and `messages` webhooks automatically. If you connect with a direct Page token instead, subscribe manually:
   ```bash
   curl -X POST "https://graph.facebook.com/v27.0/YOUR_PAGE_ID/subscribed_apps?subscribed_fields=feed,messages&access_token=YOUR_PAGE_ACCESS_TOKEN"
   ```
7. Open `http://localhost:5000` for local development, or the tunnel's public HTTPS URL when using a tunnel. The callback host follows the dashboard URL.

Before exposing the tracker through a public HTTPS tunnel, set a unique, strong `TRACKER_PASSWORD` in the private `.env` file. The dashboard and its management routes require that password; Meta’s `/webhook` endpoints remain public and verify Meta’s token/signature. Do not expose the tracker through a tunnel until the password is configured. To receive real-time events, set Meta's webhook Callback URL to the tunnel URL ending in `/webhook`, enter the exact `VERIFY_TOKEN` from `.env` in Meta, and subscribe the app to `feed` and `messages`. Keep the tunnel running; a quick-tunnel URL changes when it is recreated. The dashboard's one-minute comment sync remains a fallback for comments missed during an outage.

Use **Select Page** to sign in through Facebook Login for Business, view the Pages available to your account, and connect the Page you choose. This requires `META_LOGIN_CONFIG_ID`; the account-only **Sign in with Facebook** flow does not grant access to Page posts or comments. Page credentials for unselected Pages are kept server-side for up to 10 minutes while the selection is pending. Connecting a different Page clears the cached post list so posts from the previous Page are not used.

## Automatic Reply Rules

Manage private keyword-based replies from the dashboard. Add comma-separated keywords and a reply, then save the rule. The first enabled rule that matches a new comment sends its text only as a private reply to the commenter. Use `{name}` in the reply to insert the commenter’s name. If no enabled rule matches (including when there are no rules), the app sends `PRIVATE_DM_TEXT` from `.env` privately on every new comment to selected posts. `PUBLIC_REPLY_TEXT` remains supported only as a legacy fallback when `PRIVATE_DM_TEXT` is not set. If the fallback text is empty, the comment is skipped. The dashboard records private DM delivery separately. Delivery is subject to Meta’s app mode, Page permissions, and private-reply restrictions.

## Messenger Replies

The first incoming Messenger message from each customer receives one automatic welcome reply. Later messages from that customer are logged but do not trigger repeated automatic replies. Existing Messenger conversations and their messages are backfilled at startup and every 15 minutes; new incoming webhook messages are logged immediately. The **Messenger Users** card counts distinct contacts, and duplicate imported/webhook messages are ignored. This requires a Page token with the `MESSAGING` Page task and `pages_messaging`, `pages_manage_metadata`, and `pages_read_engagement` permissions. Meta controls whether a conversation is placed in the Page's Spam folder; the tracker cannot move it to the Inbox. If Meta does not deliver a Spam-folder conversation to the app's webhook, move it out of Spam in Meta Business Suite to continue the conversation.

Use **Refresh Posts** in the dashboard to load recent posts from the connected Page, or paste a Facebook Page post permalink into **Add a post link**. The manual link option supports standard `/posts/{id}`, `/reel/{id}`, and `permalink.php?story_fbid=...&id=...` links, and resolves Facebook `/share/...` links to their canonical permalink. Select one or more posts and save the selection. Only comments on selected posts can trigger automatic replies; with no posts selected, comments are tracked but not auto-replied to.

Selected posts are automatically synced immediately when the tracker starts, then every minute while it is running. Comments imported by this fallback, including comments already marked **Pending**, are automatically evaluated for replies using the saved rules and private fallback message. **Sync Now** is only needed to check for comments immediately; new comments received through Meta webhooks continue to be handled immediately. The app verifies the Page token permission before claiming any row; if it is missing, the comments remain pending and the failure is logged. Delivery is subject to Meta app access, Page permissions, and private-reply restrictions.

## Host on Render

The included `render.yaml` deploys the app as a Gunicorn web service with a persistent disk for the SQLite database and saved Page connection. Render persistent disks require a paid web service and have a monthly charge. Review Render's current pricing before creating the service. The new Render disk starts empty; the local `tracker.db` is intentionally excluded from Git and will not be uploaded automatically.

1. Push this project to a private GitHub repository. Do not commit `.env`, `.venv`, or `tracker.db`; these are excluded by `.gitignore`.
2. In Render, choose **New → Blueprint**, connect the repository, and deploy the `render.yaml` blueprint. Enter your Meta `META_APP_ID`, `APP_SECRET`, and `META_LOGIN_CONFIG_ID` when prompted. Render generates `FLASK_SECRET_KEY`, `TRACKER_PASSWORD`, and `VERIFY_TOKEN`; copy the generated `TRACKER_PASSWORD` and `VERIFY_TOKEN` to a secure place.
3. After the first deploy, open the service URL and sign in using the generated `TRACKER_PASSWORD`. Set the service's **Health Check Path** to `/healthz` (the Blueprint does this automatically).
4. In the Meta app configuration, add `https://YOUR-SERVICE.onrender.com/auth/facebook/callback` as a valid OAuth redirect URI. Configure the Page webhook callback as `https://YOUR-SERVICE.onrender.com/webhook`, using the generated `VERIFY_TOKEN`, and subscribe to the Page `feed` and `messages` fields.
5. In the tracker, use **Select Page** to connect your Facebook Page, then select and save the posts to track. The Page token is saved on the persistent disk; do not put it in the repository.

The service is configured to run one Gunicorn worker because the automatic comment-sync worker runs in-process. The webhook provides real-time delivery while the app is reachable; the periodic sync is a one-minute fallback. Keep the Render persistent disk attached to preserve comments, rules, and the saved Page connection across deploys.
