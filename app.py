#!/usr/bin/env python3
"""Feature flag service: deterministic percentage rollout + targeting.

Python 3 standard library only. SQLite for persistence.
Run:  python3 app.py            (PORT env, default 8021; DB_PATH env)
Test: python3 -m unittest
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SCALARS = (str, int, float, bool)


class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def bucket_for(key, user_id):
    """Stable bucket 0-99 for (flag, user). Same input -> same bucket,
    forever, on every process. That stability is what makes a rollout
    monotonic: raising the percent can only add users, never remove one."""
    digest = hashlib.sha256(f"{key}:{user_id}".encode()).hexdigest()
    return int(digest[:8], 16) % 100


# ---------- validation ----------

def _is_scalar(v):
    return isinstance(v, SCALARS)


def validate_rules(rules):
    if not isinstance(rules, list):
        raise ApiError(400, "rules must be a list")
    for r in rules:
        if not isinstance(r, dict) or set(r) != {"attribute", "operator", "value"}:
            raise ApiError(400, "each rule needs exactly attribute, operator, value")
        if not isinstance(r["attribute"], str) or not r["attribute"].strip():
            raise ApiError(400, "rule attribute must be a non-empty string")
        if r["operator"] == "equals":
            if not _is_scalar(r["value"]):
                raise ApiError(400, "equals rule value must be a scalar")
        elif r["operator"] == "in":
            if (not isinstance(r["value"], list) or not r["value"]
                    or not all(_is_scalar(v) for v in r["value"])):
                raise ApiError(400, "in rule value must be a non-empty list of scalars")
        else:
            raise ApiError(400, "rule operator must be 'equals' or 'in'")
    return rules


def validate_fields(data, partial=False):
    """Validate flag fields; return a clean dict. With partial=True only
    the fields present are checked/returned (for PUT updates)."""
    if not isinstance(data, dict):
        raise ApiError(400, "body must be a JSON object")
    out = {}
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise ApiError(400, "enabled must be a boolean")
        out["enabled"] = data["enabled"]
    elif not partial:
        out["enabled"] = True
    if "rollout_percent" in data:
        v = data["rollout_percent"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100:
            raise ApiError(400, "rollout_percent must be an integer 0-100")
        out["rollout_percent"] = v
    elif not partial:
        out["rollout_percent"] = 0
    if "rules" in data:
        out["rules"] = validate_rules(data["rules"])
    elif not partial:
        out["rules"] = []
    if "allowlist" in data:
        v = data["allowlist"]
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            raise ApiError(400, "allowlist must be a list of non-empty strings")
        out["allowlist"] = list(dict.fromkeys(v))  # de-dupe, keep order
    elif not partial:
        out["allowlist"] = []
    return out


def validate_key(key):
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise ApiError(400, "key must match [a-z0-9][a-z0-9._-]{0,63}")
    return key


def validate_context(user_id, attributes):
    if not isinstance(user_id, str) or not user_id:
        raise ApiError(400, "user_id must be a non-empty string")
    if attributes is None:
        attributes = {}
    if not isinstance(attributes, dict) or not all(
            isinstance(k, str) and _is_scalar(v) for k, v in attributes.items()):
        raise ApiError(400, "attributes must be an object of scalar values")
    return user_id, attributes


# ---------- evaluation ----------

def evaluate_flag(flag, user_id, attributes):
    """Precedence: kill switch > allowlist > targeting > rollout > off.
    The kill switch beats everything, including the allowlist: turning a
    flag off in an incident must actually turn it off for everyone."""
    bucket = bucket_for(flag["key"], user_id)
    result = {"key": flag["key"], "enabled": False, "reason": "off",
              "bucket": bucket, "version": flag["version"]}
    if not flag["enabled"]:
        result["reason"] = "kill_switch"
    elif user_id in flag["allowlist"]:
        result.update(enabled=True, reason="allowlist")
    elif any(_rule_matches(r, attributes) for r in flag["rules"]):
        result.update(enabled=True, reason="targeting")
    elif bucket < flag["rollout_percent"]:
        result.update(enabled=True, reason="rollout")
    return result


def _rule_matches(rule, attributes):
    if rule["attribute"] not in attributes:
        return False
    actual = attributes[rule["attribute"]]
    if rule["operator"] == "equals":
        return actual == rule["value"]
    return actual in rule["value"]  # operator == "in"


# ---------- storage ----------

class Store:
    def __init__(self, db_path):
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock, self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS flags ("
                " key TEXT PRIMARY KEY, enabled INTEGER NOT NULL,"
                " rollout_percent INTEGER NOT NULL, rules TEXT NOT NULL,"
                " allowlist TEXT NOT NULL, version INTEGER NOT NULL,"
                " updated_at TEXT NOT NULL)")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS flag_history ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL,"
                " version INTEGER NOT NULL, updated_at TEXT NOT NULL,"
                " snapshot TEXT NOT NULL)")

    @staticmethod
    def _row_to_flag(row):
        return {"key": row["key"], "enabled": bool(row["enabled"]),
                "rollout_percent": row["rollout_percent"],
                "rules": json.loads(row["rules"]),
                "allowlist": json.loads(row["allowlist"]),
                "version": row["version"], "updated_at": row["updated_at"]}

    def _save(self, flag):
        self.conn.execute(
            "INSERT OR REPLACE INTO flags VALUES (?,?,?,?,?,?,?)",
            (flag["key"], int(flag["enabled"]), flag["rollout_percent"],
             json.dumps(flag["rules"]), json.dumps(flag["allowlist"]),
             flag["version"], flag["updated_at"]))
        self.conn.execute(
            "INSERT INTO flag_history (key, version, updated_at, snapshot)"
            " VALUES (?,?,?,?)",
            (flag["key"], flag["version"], flag["updated_at"], json.dumps(flag)))

    def create(self, key, fields):
        with self.lock, self.conn:
            if self._get(key):
                raise ApiError(409, f"flag '{key}' already exists")
            flag = {"key": key, **fields, "version": 1, "updated_at": now()}
            self._save(flag)
            return flag

    def _get(self, key):
        row = self.conn.execute(
            "SELECT * FROM flags WHERE key=?", (key,)).fetchone()
        return self._row_to_flag(row) if row else None

    def get(self, key):
        with self.lock:
            return self._get(key)

    def list_flags(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM flags ORDER BY key").fetchall()
            return [self._row_to_flag(r) for r in rows]

    def update(self, key, fields, expected_version):
        """Optimistic concurrency: the write only lands if the version the
        client read is still current. A stale writer gets 409 instead of
        silently overwriting someone else's change (lost update)."""
        with self.lock, self.conn:
            current = self._get(key)
            if current is None:
                raise ApiError(404, f"flag '{key}' not found")
            if current["version"] != expected_version:
                raise ApiError(409, f"version conflict: expected "
                                     f"{expected_version}, current is "
                                     f"{current['version']}")
            flag = {**current, **fields, "key": key,
                    "version": current["version"] + 1, "updated_at": now()}
            self._save(flag)
            return flag

    def history(self, key):
        with self.lock:
            rows = self.conn.execute(
                "SELECT version, updated_at, snapshot FROM flag_history"
                " WHERE key=? ORDER BY version", (key,)).fetchall()
            return [{"version": r["version"], "updated_at": r["updated_at"],
                     "snapshot": json.loads(r["snapshot"])} for r in rows]

    def evaluate(self, user_id, attributes, keys=None):
        flags = self.list_flags()
        by_key = {f["key"]: f for f in flags}
        wanted = keys if keys is not None else [f["key"] for f in flags]
        results = {}
        for key in wanted:
            flag = by_key.get(key)
            # Unknown flag in evaluation is a safe default (off), not an
            # error: a typo'd flag must never crash the calling app.
            results[key] = (evaluate_flag(flag, user_id, attributes) if flag
                            else {"key": key, "enabled": False,
                                  "reason": "not_found", "bucket": None,
                                  "version": None})
        return results


# ---------- HTTP ----------

def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_000_000:
                raise ApiError(400, "body too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                return json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "body must be valid JSON")

        def _handle(self, method):
            parsed = urlparse(self.path)
            parts = [unquote(p) for p in parsed.path.split("/") if p]
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            try:
                if method == "GET" and parts == ["health"]:
                    return self._send(200, {"status": "ok"})
                if method == "POST" and parts == ["flags"]:
                    data = self._body()
                    if not isinstance(data, dict):
                        raise ApiError(400, "body must be a JSON object")
                    key = validate_key(data.get("key"))
                    flag = store.create(key, validate_fields(data))
                    return self._send(201, flag)
                if method == "GET" and parts == ["flags"]:
                    return self._send(200, {"flags": store.list_flags()})
                if method == "POST" and parts == ["evaluate"]:
                    data = self._body()
                    if not isinstance(data, dict):
                        raise ApiError(400, "body must be a JSON object")
                    user_id, attrs = validate_context(
                        data.get("user_id"), data.get("attributes"))
                    keys = data.get("keys")
                    if keys is not None and (
                            not isinstance(keys, list)
                            or not all(isinstance(k, str) and k for k in keys)):
                        raise ApiError(400, "keys must be a list of strings")
                    return self._send(200, {"user_id": user_id, "results":
                                            store.evaluate(user_id, attrs, keys)})
                if len(parts) >= 2 and parts[0] == "flags":
                    key = validate_key(parts[1])
                    if method == "GET" and len(parts) == 2:
                        flag = store.get(key)
                        if flag is None:
                            raise ApiError(404, f"flag '{key}' not found")
                        return self._send(200, flag)
                    if method == "PUT" and len(parts) == 2:
                        data = self._body()
                        if not isinstance(data, dict):
                            raise ApiError(400, "body must be a JSON object")
                        expected = data.get("expected_version")
                        if isinstance(expected, bool) or not isinstance(expected, int):
                            raise ApiError(400, "expected_version (integer) is required")
                        flag = store.update(key, validate_fields(data, partial=True),
                                            expected)
                        return self._send(200, flag)
                    if method == "GET" and parts[2:] == ["evaluate"]:
                        user_id = query.pop("user_id", None)
                        user_id, attrs = validate_context(user_id, query)
                        result = store.evaluate(user_id, attrs, [key])[key]
                        return self._send(200, result)
                    if method == "GET" and parts[2:] == ["history"]:
                        if store.get(key) is None:
                            raise ApiError(404, f"flag '{key}' not found")
                        return self._send(200, {"key": key,
                                                "history": store.history(key)})
                raise ApiError(404, "not found")
            except ApiError as e:
                return self._send(e.status, {"error": e.message})
            except Exception:
                return self._send(500, {"error": "internal error"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

    return Handler


def main():
    port = int(os.environ.get("PORT", "8021"))
    store = Store(os.environ.get("DB_PATH", "flags.db"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(store))
    print(f"feature-flag-service listening on :{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
