# QueueFlow — multi-tenant queue management for banks & service organizations

A working reference application with three role-separated views:

![Customer dashboard](docs/screenshots/customer-dashboard.png)

| Role | Page | What it does |
|---|---|---|
| **Customer** | `/customer` | Joins a branch queue, gets a queue number, watches position/ETA live, gets a **five-minute alert**, sees an alert inbox |
| **Organization** | `/org` | Staff issue walk-in numbers, call the next customer, mark served / no-show, advance the line, watch the waiting list live. Scoped to **their own branch only** |
| **Administrator** | `/admin` | Platform-wide monitoring: active queues per branch, numbers issued, wait states, notifications sent, scheduler health |
| **Everyone** | `/profile` | Account settings reached from the avatar menu in the header: edit name, email, mobile number (the alert destination), review your queue history, change password |

A public, no-login **queue status board** (`/org/{id}`) shows "now serving" and the waiting numbers, so a branch can put it on a lobby screen.

---

## Quick start

```bash
cd queueflow
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python seed.py                 # creates the database + demo data
uvicorn app.main:app --reload  # http://127.0.0.1:8000
```

> Before starting the app, set a private `SECRET_KEY` of at least 32 characters.
> For a local-only key, run `export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"`
> in the same shell. Keep and reuse the same value across restarts. Other settings
> have development defaults; use `.env` for persistent configuration.

### Demo accounts (created by `seed.py`)

| Role | Email | Password |
|---|---|---|
| Customer | `amina@example.com` | `password123` |
| Organization (First Trust Bank) | `sonic.karachi@example.com` | `password123` |
| Administrator | `admin@queueflow.app` | `admin1234` |

More customers: `ibrahim@example.com`, `grace@example.com`, `nura@example.com` (same password).
Staff for the other branches: `halima.unity@example.com`, `musa.clinic@example.com`.

### Try the five-minute alert in 30 seconds

1. Sign in as the organization (`sonic.karachi@example.com`) in one browser, and as a customer
   (`ibrahim@example.com`, not Amina — she is already being served) in another.
2. On the customer page, take a number at **National Health Clinic** (empty queue → alerted at
   once) or at First Trust Bank (check the countdown).
3. On the org page press **Serve & call next →**. The org's next waiting customer immediately
   gets the five-minute alert when their estimated wait drops into the window; press again and
   watch each ticket's position, ETA, and "alerted" badge change — all pushed live without reload.
4. The alert text is printed in the server log as a **simulated SMS**, and stored in the
   customer's **Alert inbox**.

---

## Architecture

```
 Browser (Jinja pages + vanilla JS)
   │  HTML pages                    ┌──────────── SSE stream (/api/.../stream)
   ▼                                ▼
 FastAPI routers ──────────────► Service layer ──────────────► SQLAlchemy models
  auth / public / customer /       queue_service.py            organizations, users,
  organization / admin             notifications.py            tickets, notifications
                                   scheduler.py (daemon thread)
   ▲
   └── in-process RealtimeHub (pub/sub → SSE)
```

**Stack:** Python 3.10+, FastAPI (HTTP + SSE), SQLAlchemy 2.0 ORM, SQLite by default —
switch to PostgreSQL by setting `DATABASE_URL=postgresql+psycopg://…`. Jinja2 server-rendered
pages with small vanilla-JS layers for live updates. No frontend build step.

### Project layout

```
queueflow/
├─ app/
│  ├─ main.py                 # FastAPI app, lifespan (DB init, scheduler start, hub binding)
│  ├─ config.py               # env-driven settings
│  ├─ database.py             # engine, sessions, Base
│  ├─ models.py               # Organization, User, Ticket, Notification
│  ├─ templating.py           # Jinja env + shared helpers
│  ├─ services/
│  │  ├─ auth.py              # PBKDF2 hashing, signed-cookie sessions, role helpers
│  │  ├─ queue_service.py     # issue / call / serve / no-show / cancel / estimates / snapshots
│  │  ├─ notifications.py     # message templates + pluggable delivery adapter
│  │  ├─ scheduler.py         # background sweep thread
│  │  └─ realtime.py          # in-process hub bridging sync code ↔ SSE
│  ├─ routers/
│  │  ├─ auth.py              # /login /register /logout + require_role guard
│  │  ├─ public.py            # / landing, /org/{id} board, public streams
│  │  ├─ customer.py          # /customer page, join/cancel, customer stream
│  │  ├─ organization.py      # /org desk, call-next/advance/serve/no-show/settings
│  │  └─ admin.py             # /admin monitoring, /api/admin/stats, manual sweep
│  ├─ templates/              # base, landing, login, register, customer, org, admin, board
│  └─ static/                 # styles.css, app.js
├─ seed.py                    # demo data
├─ test_app.py                # end-to-end tests (stdlib unittest)
└─ requirements.txt
```

### Data model

```
Organization 1──* User (org_admin)         one tenant = one branch, one live queue
Organization 1──* Ticket
Ticket       *──1 User (customer, nullable — walk-ins have no account)
Ticket       1──* Notification
```

* `Ticket.status`: `waiting → called → served | no_show`, or `cancelled` by the customer.
* Every `Ticket` and `Notification` stores `organization_id`, and **every organization-scoped
  query filters on it** — a staff member can only act on their own org's tickets (covered by a
  test).
* `Ticket.notified_at` guarantees the five-minute alert is sent **at most once** per ticket.

---

## The five-minute notification (the core requirement)

The alert is **position-driven, never a fixed delay from join time**:

1. For every waiting ticket, its **position** = number of waiting tickets ahead + 1.
2. Its **estimated wait** = `(position − 1) × avg_service_minutes ÷ counters_open`.
   Both inputs are per-organization settings the branch controls.
3. The alert fires when the **current** estimated wait is ≤ `NOTIFY_LEAD_SECONDS` (default 300 s,
   configurable). So:
   * a customer who advances faster (shorter line, an extra counter opened) is alerted **sooner**;
   * a stalled queue **delays** the alert — no one is told "five minutes" while 40 minutes of
     line remains.
4. The check (`queue_service.sweep_notifications`) runs:
   * **after every queue mutation** (join, call, serve, no-show, cancel, settings change), and
   * **every 10 s from a background scheduler thread** (`SCHEDULER_INTERVAL_SECONDS`), so alerts
     still fire when nobody is clicking anything.

`Ticket.notified_at` makes it idempotent; the tests verify no duplicates and that a ticket that
has just been **called** never also receives a stale five-minute alert.

**When someone is called** they get a separate "it's your turn" alert.

### Notification channel — decision & how to change it

**Chosen: simulated SMS to the server console + an in-app inbox that always appears on the
customer's page.** Rationale: the requirements leave the channel open, and a demo must work with
zero third-party credentials. Every notification is persisted and shown in the UI regardless of
channel.

To plug in a real channel (Twilio SMS, SMTP email, FCM push):

1. Add an adapter class in `app/services/notifications.py` with a
   `send(self, *, to, message)` method.
2. Return it from `get_channel()` for a new `NOTIFICATION_CHANNEL` value.

Nothing else changes — all callers use `send_five_minute()` / `send_called()`.

## Access control — decisions

* Sessions are time-limited, signed HTTP-only cookies (`itsdangerous`), passwords hashed with
  PBKDF2-SHA256 (200k rounds). Authenticated form posts require a session-bound CSRF token;
  login and registration validate the CSRF token or same-origin request. `SECRET_KEY` is
  mandatory and has no built-in default.
* Login and registration from opaque (`Origin: null`) iframe contexts are blocked by default.
  Set `ALLOW_OPAQUE_ORIGIN_AUTH=true` only when the embedding site is trusted and that preview
  flow is required; authenticated state-changing requests still require their session CSRF token.
* Three roles, each with its own guard (`require_role`). Role mismatch redirects to the user's own
  home; unauthenticated API calls get redirects (HTML) or `401` (streams).
* **Tenant isolation** is enforced in the service layer: `_org_ticket()` loads a ticket and rejects
  it if `ticket.organization_id != current_org.id`, with the same error as "not found" so ticket
  IDs cannot be probed cross-tenant.
* Organizations **cannot** see other organizations' queues on any page; the admin is read-only.

## Queue scoping — decision

An **Organization row is a single branch/location** with exactly one live queue. A bank with five
branches has five Organization rows (name + branch fields, optionally the same owning group). This
keeps the model simple and is easy to extend later: add a `group_id` to `Organization` and filter
the customer directory by it.

Other decisions:

* **Queue numbers** are sequential integers per organization, displayed with the org's initial
  (`F-001`, `U-001`) for readability; per-day sequence reset is a small change in `_next_number`.
* **Walk-ins** (no customer account) are supported: staff issue a number with an optional name.
  Alerts for walk-ins are logged as simulated SMS and shown in the org's notification feed.
* **Wait estimates** use branch-configured `avg_service_minutes ÷ counters_open`. They drive the
  alert window and are shown as "~N min" everywhere.

---

## Important endpoints

| Method & path | Purpose |
|---|---|
| `GET /` | Landing page with live branch directory |
| `GET/POST /login`, `/register`, `POST /logout` | Auth |
| `GET /customer` | Customer dashboard |
| `POST /customer/join/{org_id}` / `POST /customer/cancel/{ticket_id}` | Join / leave a queue |
| `GET /api/customer/stream` | SSE: live positions, countdowns, alerts |
| `GET /org` | Organization desk (own branch only) |
| `POST /org/call-next`, `/org/advance`, `/org/walk-in` | Line operations |
| `POST /org/tickets/{id}/serve`, `/org/tickets/{id}/no-show` | Per-ticket actions |
| `POST /org/settings` | Service time, counters, open/closed |
| `GET /api/org/stream` | SSE: live org queue |
| `GET /org/{id}` (public), `GET /api/public/org/{id}/stream` | Lobby board |
| `GET /admin`, `GET /api/admin/stats`, `POST /admin/run-sweep` | Monitoring + manual sweep trigger |
| `GET /profile`, `POST /profile`, `POST /profile/password` | Account settings: details + password |
| `GET /health` | Health check |

## Testing

```bash
python -m unittest test_app -v
```

18 tests cover: number issuance, double-join prevention, closed queues, counter capacity,
serve-and-call-next,
cross-tenant ticket rejection, position-driven alerts, alert reaction to opening a counter,
idempotency, no stale five-minute alert after a ticket is called, empty-line advancement,
walk-in input limits, redirect validation, malformed password hashes, password-change
session invalidation, anonymous session template state, inline JSON escaping, and role routing.

## Screenshots

| | |
|---|---|
| **Customer dashboard** — live position, countdown, alert inbox | **Organization desk** — call next, advance, walk-ins |
| ![Customer](docs/screenshots/customer-dashboard.png) | ![Org desk](docs/screenshots/org-desk.png) |
| **Administrator** — active queues, numbers issued, notifications | **Public lobby board** — no login required |
| ![Admin](docs/screenshots/admin-monitoring.png) | ![Board](docs/screenshots/public-board.png) |

## Sessions in embedded previews (important)

The hosted preview renders this app inside a **sandboxed iframe with an opaque origin**.
Browsers block *all* cookies in that context — no combination of `SameSite`/`Secure`
flags can help. The app therefore supports two session transports:

| Mode | How | When |
|---|---|---|
| **Cookie** (default locally) | signed HttpOnly session cookie | `http://localhost`, and any normal HTTPS deployment |
| **URL token** | signed `?s=<token>` carried on every link, form, redirect and SSE stream | hosted previews / sandboxed frames |

`FORCE_URL_SESSIONS` selects URL mode; it is **on automatically on hosted previews** and
off for local development. The token is HMAC-signed with `SECRET_KEY`, carries the user id and a CSRF nonce,
and is exactly the value the cookie would hold — it is not a password. Because it is
visible in the URL, treat URL mode as a preview/development convenience; enable
`SECURE_COOKIES=true` + cookies for production.

Two safety nets exist so sign-in never fails silently:

1. **`/session-help`** — if a sign-in POST succeeds but the browser withholds the cookie
   (and URL mode is off), the user gets an explanation page instead of an endless loop.
2. **Input preservation** — failed sign-ins keep the typed email; validation errors keep
   the whole form.

## Production notes

* Set a random `SECRET_KEY`, `SECURE_COOKIES=true`, and use PostgreSQL (`DATABASE_URL`). Run behind HTTPS;
  SSE works through standard reverse proxies (nginx needs `proxy_buffering off;` for the
  `/api/*/stream` paths, or honor `X-Accel-Buffering: no` which the app already sends).
* Run **one** application worker: the realtime hub and scheduler are in-process. To scale out,
  move `realtime.py` to Redis pub/sub and the scheduler to a single elected worker (e.g. a cron
  job calling `POST /admin/run-sweep`), plus a shared session secret. These are isolated modules
  on purpose.
* Seed a platform admin by editing/creating `User(role="platform_admin", ...)` —
  deliberately there is no public sign-up for staff or admin roles.
