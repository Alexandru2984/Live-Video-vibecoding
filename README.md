# micutu chat

Real-time Romanian-language chat and group video calls, built with Django 6, Django Channels, Daphne and browser WebRTC. Pages are server-rendered; styles, fonts, icons and JavaScript modules are self-hosted and need no build step.

## Features

- Public room directory with categories, server-side search, live occupancy, filters, pagination and public previews, plus a Ctrl+K room switcher.
- Private rooms with explicit invitation consent, revocable links, member removal and voluntary departure. Direct conversations are restricted to their two participants.
- Persistent favorites, per-account unread markers, direct conversation shortcuts, saved messages and profile settings, including an option to decline new direct conversations.
- Live chat, paginated history and reconnect recovery, replies, editing, reactions, pinned messages, mentions, rich text, room topics and interactive polls.
- Images, voice messages and profile pictures. Images are re-encoded on the server, which removes embedded metadata, and every file is served only after a room access check.
- X and O, Connect Four, dice, coin flips and other commands whose results come from the server, and a shared whiteboard kept in memory while someone has it open.
- An activity page and a live inbox socket for mentions, replies, direct messages and incoming direct calls. Read receipts in direct conversations can be turned off.
- Room moderators, temporary or permanent mutes and bans, slow mode, a moderation log, ownership transfer and personal blocks. Message reports are reviewed in Django admin and keep a copy of the reported content after deletion.
- Two-step login (TOTP), single-use recovery codes and a list of signed-in devices that can be revoked.
- Group video and voice calls with WebRTC, a device preview before joining, listen-only participation, screen sharing, hand raising, reactions, fullscreen and mobile wake lock. TURN credentials are time-limited and relay-only mode fails closed.
- Responsive light and dark themes, keyboard-accessible controls, an installable PWA and optional sound/desktop notifications.
- User profiles, account/password management, room transcripts and account data downloads.
- Public help and privacy pages, canonical URLs, crawlable public room previews, XML sitemap, Open Graph, JSON-LD and `security.txt`.

## Local development

Use Python 3.12 or newer (the application is tested on 3.12, 3.13 and 3.14).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export DJANGO_DEBUG=True
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Open <http://127.0.0.1:8000/>. The optional `./init_app.sh` also runs migrations, collects static assets and creates three example public rooms. Keep development databases and credentials separate from production.

## Configuration

Production uses a systemd environment file outside the repository. Never store real credentials in Git.

| Variable | Default / purpose |
| --- | --- |
| `DJANGO_SECRET_KEY` | Required outside debug mode. Use a unique random key. |
| `DJANGO_DEBUG` | `False`. Enable only for local development. |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,video.micutu.com`; configure for the actual host. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://video.micutu.com`; exact HTTPS origins for browser forms. |
| `DJANGO_PUBLIC_ORIGIN` | `https://video.micutu.com` in production; canonical HTTPS origin for public metadata and invitation links. |
| `DJANGO_WEBSOCKET_ORIGINS` | The public origin by default. Comma-separated exact HTTPS origins, with ports when required. |
| `DJANGO_TRUSTED_PROXY_NETWORKS` | `127.0.0.1/32,::1/128`; only these proxies may provide forwarded client IP and TLS information. |
| `DJANGO_DATABASE_PATH` | Absolute SQLite path. Production uses an isolated state directory such as `/var/lib/video/db.sqlite3`. |
| `DJANGO_MEDIA_ROOT` | Absolute directory for processed uploads; defaults to `media/` next to the database. Never expose it through the web server. |
| `UPLOAD_QUOTA_MB` | 100 MB of stored files per account. Uploads also stop when less than 2 GB of disk space is free. |
| `STAFF_2FA_REQUIRED` | `True`; staff must enable two-step login before the admin site opens. |
| `REDIS_URL` | Shared channels and rate-limit cache, recommended for production. Local development uses in-memory services when unset. |
| `DJANGO_LOG_LEVEL` | `INFO`. |
| `ALLOW_REGISTRATION` | `True`; disable public sign-up when appropriate. |
| `REGISTRATION_RATE_LIMIT` | 5 successful registrations per client IP per hour, plus a separate attempt ceiling. |
| `LOGIN_RATE_LIMIT` | 10 failed attempts per IP or normalized username per ten minutes; the app and admin share the budget. |
| `ROOM_CREATION_RATE_LIMIT` | 10 rooms per account per hour. |
| `ROOM_INVITE_RATE_LIMIT` | 30 invitation links per owner per hour. |
| `MAX_SOCKET_CONNECTIONS` | 500 simultaneous sockets per Daphne process. |
| `MAX_SOCKET_CONNECTIONS_PER_USER` | 8 simultaneous sockets per account per process. |
| `MAX_ROOM_CONNECTIONS` | 100 simultaneous sockets per room per process. |
| `MAX_CALL_PARTICIPANTS` | 6 peers per mesh call. |
| `STUN_URLS` | Comma-separated STUN URLs; defaults to Google STUN. |
| `TURN_URLS` | Comma-separated TURN/TURNS URLs. |
| `TURN_SHARED_SECRET` | Shared coturn REST authentication secret; never exposed to browsers. |
| `TURN_CREDENTIAL_TTL` | 14400 seconds. |
| `WEBRTC_FORCE_RELAY` | `False`; when enabled, calls require configured TURN servers. |
| `SENTRY_DSN` | Optional error tracking. Request bodies, local variables and breadcrumbs are excluded. |

## Security and privacy

Django provides password hashing, CSRF protection and secure session cookies. Session and CSRF cookies use the `__Host-` prefix over HTTPS. Application middleware adds a content security policy with script nonces and no inline styles, anti-framing, restrictive browser permissions and cache protections. Socket authorization is checked on connection and on outgoing and incoming events. Production origins include scheme and port. Signaling is restricted to peers currently participating in the same call. Room group identity and invitation signatures are bound to the immutable database room ID. Kicking a private member or changing room visibility invalidates earlier invitations.

The TLS-terminating reverse proxy must overwrite forwarded headers and accept traffic only from its authorized upstreams. The app should listen on a private interface. The live deployment uses a private Daphne listener and an nginx/Cloudflare HTTPS route. Shared Redis rate limits complement per-process connection capacity. Presence and call occupancy are intentionally scoped to the current single Daphne process. Use shared presence/call membership before adding workers.

Chat messages are stored on the server and are available to authorized room participants and administrators with appropriate permissions. WebRTC sends media peer-to-peer or via TURN. Direct connections may disclose peer IP addresses. See [the WebRTC guide](VIDEO_STREAMING_GUIDE.md) for deployment details. Private content and authenticated pages are excluded from indexing, and the service worker does not cache conversation history.

## Deployment and operations

The existing service is deployed independently from GitHub Actions. Apply changes only during an authorized deployment, with a verified backup and rollback plan.

```bash
sudo scripts/release.sh                # publish the newest commit of master
sudo scripts/release.sh --prepare      # build and check it without switching
sudo scripts/release.sh --rollback     # go back to the release before
```

### Releases

Each release is a directory with its own source, packages and static files, `/opt/video/releases/<commit>`, and `/opt/video/current` names the live one. The service runs from `current`, and the reverse proxy serves `/static/` from `current/staticfiles`. Nothing is built or collected in the directory that is being served. The script:

1. accepts only a commit of `origin/master` whose CI run succeeded;
2. builds the release as an unprivileged account and checks that the service and the proxy can read every file;
3. validates the production settings, applies pending migrations to a copy of the database, compares the models with it, and starts the release on a private port to read its pages;
4. starts the *running* release on the migrated copy too. Code can go back and the database cannot, so a migration that the running release does not support is refused;
5. copies the database to `before-migration/` in the state directory if there are migrations, applies them, moves `current` in one rename and restarts the service;
6. checks that the new process answers, that pages and their static files load, that an anonymous visitor is sent to the login page and that the WebSocket stack works. If not, the previous release comes back.

The last line states the result: `DEPLOYED`, `ALREADY DEPLOYED`, `REFUSED` (nothing was touched), `BLOCKED` (exit code 75: another release is running or CI has not finished), `FAILED, PREVIOUS RELEASE RESTORED` or `FAILED, NEEDS A PERSON`. The live and the previous release are kept.

A migration that is refused because there is no way back needs two releases: first one whose code works with both schemas, then the one that removes the old columns or tables.

`sudo scripts/test_release.sh` runs all of this against a separate service, database and directory. CI runs it for every change.

### Notes

The release that introduces two-step login renames the session cookie, so everyone signs in once more, and staff accounts must enable two-step login at `/account/security/` before opening `/admin/`. Invitation links from releases using name-bound signatures must be regenerated. Existing users, room membership and messages are retained by the database migrations. New migrations add room preferences, saved messages, reports and a profile setting with compatible defaults.

- Health check: `GET /healthz` returns 200 when the database and configured cache are reachable, otherwise 503.
- History retention: `python manage.py purge_messages --days 90 [--room NAME] [--dry-run]`. Run it as the service account with the service's `DJANGO_DATABASE_PATH`: without it, the command works on the development database in the checkout.
- Account password rotation: `python manage.py rotate_credentials USERNAME`, or `--staff` for staff. Run interactively and store the generated credentials securely.
- Backups: `scripts/backup_db.sh` with an explicit `DJANGO_DATABASE_PATH`, private `BACKUP_DIR` and optional positive `KEEP` (default 14). Uploaded files are separate: copy `DJANGO_MEDIA_ROOT` as well, for example with `rsync -a`.
- The current export endpoints return the newest 500 room messages and 1000 authored account messages, with explicit truncation metadata. Account downloads also include room preferences, saved-message IDs and report metadata. For large histories, pagination remains available through the room history endpoint.

## Development checks

```bash
export DJANGO_SECRET_KEY=local-test-key-not-for-production-abcdefghijklmnopqrstuvwxyz0123456789
export DJANGO_DEBUG=False
python manage.py check --deploy --fail-level WARNING
python manage.py makemigrations --check --dry-run
python manage.py collectstatic --noinput
python manage.py test --parallel auto
ruff check .
find chat/static -name '*.js' -print0 | xargs -0 -n1 node --check
```

GitHub Actions runs lint, Python dependency audit, vendor integrity and npm audit, the full Django suite on Python 3.12–3.14, a Redis-backed suite and four browser flows with real WebRTC negotiation and synthetic camera/microphone streams. To run the browser test locally in a development environment:

```bash
pip install playwright==1.65.1
python -m playwright install chromium
python scripts/browser_smoke.py            # or one of: conversation media call moderation
```

The browser test starts its own loopback server and temporary database. It exercises messaging, images, voice messages, games, the whiteboard, calls between two people, invitations, mutes and bans on desktop and phone layouts, and fails on script errors, content policy violations or horizontal overflow.

### Self-hosted browser dependencies

`package-lock.json` pins the Sofia Sans fonts and Bootstrap Icons. Node is needed only to verify or deliberately update them. The application serves the committed font files and an SVG sprite with the icons in use.

```bash
npm ci --ignore-scripts
python scripts/vendor_assets.py --check
npm audit --omit=dev --audit-level=moderate
```

After an intentional version change, regenerate the assets with `python scripts/vendor_assets.py`, run the checks and review the vendor diff. The script also copies the upstream license files.

## Project layout

- `websocket_project/` — Django settings, HTTP/ASGI routing and production security configuration.
- `chat/` — models, authorization, HTTP views, WebSocket consumers, templates, static assets and migrations.
- `chat/tests/` — domain, HTTP, security, moderation and WebSocket regression tests.
- `scripts/` — SQLite backup, browser integration smoke test and vendor asset verification.
- `.github/workflows/ci.yml` — automated checks.

## License

[MIT](LICENSE). The bundled fonts and icons keep their own licenses, stored next to them in `chat/static/`.
