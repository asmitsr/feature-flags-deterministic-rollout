# Feature Flag Service

A small feature-flag service with **deterministic percentage rollout**,
targeting rules, an allowlist, a kill switch, and optimistic-concurrency
updates. Python 3 standard library only, SQLite for persistence — no
dependencies to install.

> Note: this is an original fill-in topic in a 30-project backend series,
> written from scratch to teach the mechanism below.

## What it does

- Create flags with a `key`, an `enabled` kill switch, a
  `rollout_percent` (0–100), targeting `rules`, and an `allowlist` of
  user ids.
- Evaluate one flag, or **all flags for a user in one call**
  (`POST /evaluate`), given a `user_id` and optional `attributes`
  (e.g. `{"country": "BD", "plan": "pro"}`).
- Every evaluation returns *why*: `kill_switch`, `allowlist`,
  `targeting`, `rollout`, `off`, or `not_found` — plus the user's
  bucket (0–99) and the flag version, so "why does this user see it?"
  is always answerable.
- Updates require the version the client read (`expected_version`).
  A stale writer gets `409` instead of silently overwriting someone
  else's change. Every version is kept in a history table.

### Evaluation precedence

1. **Kill switch** — `enabled: false` means off for *everyone*,
   including the allowlist. In an incident, off must mean off.
2. **Allowlist** — named user ids are on regardless of bucket.
3. **Targeting** — any matching rule turns it on regardless of bucket.
   Rules are `attribute equals value` or `attribute in [values]`.
4. **Rollout** — on if the user's bucket is below `rollout_percent`.
5. Otherwise **off**. An unknown flag key evaluates to off with
   reason `not_found` (a safe default, never an error for the caller);
   `GET /flags/{key}` for an unknown key is a `404`.

## The system-design lesson

**Deterministic bucketing instead of randomness.** A naive rollout
flips a coin per request, so a user flickers in and out of a feature
between page loads. Instead, hash the flag key and user id:

```
bucket = sha256("flag-key:user-id") mod 100      # stable 0-99
on     = bucket < rollout_percent
```

Because the bucket never changes, the same user always gets the same
answer — from any process, after any restart, with no per-user state
stored anywhere. And because the comparison is a threshold, rollouts
are **monotonic**: going 10% → 25% → 50% only ever *adds* users; nobody
who had the feature loses it mid-rollout. (Both properties are tested.)

Two supporting ideas ride along:

- **Kill switch first.** Flags are an incident tool as much as a
  release tool; the emergency off path must beat every other rule.
- **Optimistic concurrency.** Two people editing the same flag in two
  tabs is the classic lost-update bug. Version-checked writes turn it
  into a visible `409` the loser can retry from, instead of silent
  data loss — without holding locks across HTTP requests.

## Architecture

```
 client app / admin UI
        |
        |  HTTP JSON
        v
 +-------------------+        +----------------------+
 | ThreadingHTTP     |------->| Store (thread lock,  |
 | Server + handler  |        | WAL, transactions)   |
 | validation, 400s  |        +----------+-----------+
 +---------+---------+                   |
           |                             v
           |                    +------------------+
           |                    | SQLite           |
           |                    |  flags           |
           |                    |  flag_history    |
           v                    +------------------+
   evaluate_flag()  (pure function)
     kill switch > allowlist > targeting
       > sha256(key:user) % 100 < rollout_percent
```

Evaluation is a pure function of (flag, user, attributes) — no I/O —
which is what makes it cheap, testable, and identical everywhere.
Storage is only touched to read/write flag definitions.

## API

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness check → `{"status": "ok"}` |
| `POST` | `/flags` | Create a flag (`201`; `409` if key exists) |
| `GET` | `/flags` | List all flags, sorted by key |
| `GET` | `/flags/{key}` | One flag (`404` if unknown) |
| `PUT` | `/flags/{key}` | Partial update; body must include `expected_version` (`409` if stale) |
| `GET` | `/flags/{key}/history` | Every past version of the flag |
| `POST` | `/evaluate` | Evaluate all flags, or `keys` subset, for one user/context |
| `GET` | `/flags/{key}/evaluate?user_id=u1&country=BD` | Evaluate one flag; extra query params are attributes |

Flag fields: `key` (`[a-z0-9][a-z0-9._-]{0,63}`), `enabled` (bool,
default `true`), `rollout_percent` (int 0–100, default `0`), `rules`
(list of `{"attribute", "operator": "equals"|"in", "value"}`),
`allowlist` (list of user-id strings). Responses add `version` and
`updated_at`. Invalid input → `400` with `{"error": "..."}`.

### Examples

```bash
# Create a flag: off for the public, on for BD users and one tester
curl -X POST localhost:8021/flags -H 'Content-Type: application/json' -d '{
  "key": "checkout-v2",
  "rollout_percent": 0,
  "rules": [{"attribute": "country", "operator": "equals", "value": "BD"},
            {"attribute": "plan", "operator": "in", "value": ["pro", "team"]}],
  "allowlist": ["u-admin"]
}'

# Evaluate everything for one user in one call
curl -X POST localhost:8021/evaluate -H 'Content-Type: application/json' -d '{
  "user_id": "u1", "attributes": {"country": "BD", "plan": "free"}
}'
# {"user_id": "u1", "results": {"checkout-v2":
#   {"key": "checkout-v2", "enabled": true, "reason": "targeting",
#    "bucket": 37, "version": 1}}}

# Ramp the rollout to 25% (version-checked)
curl -X PUT localhost:8021/flags/checkout-v2 \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 1, "rollout_percent": 25}'

# Emergency: kill switch off for everyone
curl -X PUT localhost:8021/flags/checkout-v2 \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 2, "enabled": false}'
```

## Run and test

```bash
python3 app.py                       # PORT env (default 8021), DB_PATH env (default flags.db)
PORT=8021 DB_PATH=/tmp/flags.db python3 app.py
python3 -m unittest -v               # tests use temp DBs, nothing to set up
```

## Production scaling — honest version

This is a teaching implementation. It does **not** use Redis, a CDN,
PostgreSQL, or any hosted flag platform (LaunchDarkly, Split, etc.) —
flag definitions live in one SQLite file and every evaluation reads
them from that process. That is fine for one small service and wrong
for a fleet. A production version would change the *delivery*, not the
*math*:

- **Push, don't poll per request.** Real systems stream flag changes to
  an SDK embedded in each app (SSE/long-polling), so evaluation happens
  in-process with zero network hops and works during an outage of the
  flag service itself. The pure `evaluate_flag()` here is exactly the
  part that would move into that SDK — the deterministic bucket means
  every replica agrees without coordination.
- **Cache definitions at the edge.** Flag configs are tiny and read
  constantly, written rarely: a CDN or Redis cache with version-based
  invalidation fits perfectly. The `version` field already gives cache
  keys and staleness checks something to hold on to.
- **PostgreSQL for the control plane.** Many writers, audit queries,
  environments (dev/staging/prod), and approval workflows outgrow a
  single SQLite file; the optimistic-concurrency check becomes a
  `WHERE version = ?` clause, same idea.
- **What else production adds:** authentication/authorization on admin
  endpoints (this demo has none — do not expose it publicly as-is),
  per-environment flags, multivariate flags (string/JSON values, not
  just on/off), scheduled ramps, stale-flag cleanup reminders, and
  exposure logging so experiments can measure who actually saw what.
- **What does not change:** sha256 bucketing, monotonic thresholds,
  kill-switch precedence, and version-checked writes. Those are the
  load-bearing ideas, and they scale as-is.
