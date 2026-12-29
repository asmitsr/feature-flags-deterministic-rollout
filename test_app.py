import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import app


def flag(key="new-ui", enabled=True, rollout=0, rules=None, allowlist=None, version=1):
    return {"key": key, "enabled": enabled, "rollout_percent": rollout,
            "rules": rules or [], "allowlist": allowlist or [],
            "version": version, "updated_at": "2026-01-01T00:00:00Z"}


class BucketingTests(unittest.TestCase):
    def test_bucket_is_deterministic_and_in_range(self):
        for user in ("u1", "u2", "someone-else"):
            b = app.bucket_for("new-ui", user)
            self.assertEqual(b, app.bucket_for("new-ui", user))
            self.assertTrue(0 <= b <= 99)

    def test_same_user_same_result_every_time(self):
        f = flag(rollout=50)
        results = {app.evaluate_flag(f, "u42", {})["enabled"] for _ in range(20)}
        self.assertEqual(len(results), 1)

    def test_rollout_is_monotonic(self):
        # Raising the percent never removes a user who already had it.
        users = [f"user-{i}" for i in range(300)]
        previous = set()
        for percent in (0, 1, 10, 25, 50, 75, 99, 100):
            current = {u for u in users
                       if app.evaluate_flag(flag(rollout=percent), u, {})["enabled"]}
            self.assertTrue(previous <= current,
                            f"users lost going to {percent}%: {previous - current}")
            previous = current
        self.assertEqual(len(previous), len(users))  # 100% = everyone

    def test_rollout_distribution_is_roughly_uniform(self):
        users = [f"user-{i}" for i in range(2000)]
        on = sum(app.evaluate_flag(flag(rollout=30), u, {})["enabled"] for u in users)
        self.assertTrue(0.24 < on / len(users) < 0.36, on)

    def test_zero_and_hundred_percent(self):
        self.assertFalse(app.evaluate_flag(flag(rollout=0), "u1", {})["enabled"])
        r = app.evaluate_flag(flag(rollout=100), "u1", {})
        self.assertTrue(r["enabled"])
        self.assertEqual(r["reason"], "rollout")


class PrecedenceTests(unittest.TestCase):
    def test_kill_switch_beats_allowlist_targeting_and_rollout(self):
        f = flag(enabled=False, rollout=100, allowlist=["u1"],
                 rules=[{"attribute": "country", "operator": "equals", "value": "BD"}])
        r = app.evaluate_flag(f, "u1", {"country": "BD"})
        self.assertFalse(r["enabled"])
        self.assertEqual(r["reason"], "kill_switch")

    def test_allowlist_beats_rollout(self):
        r = app.evaluate_flag(flag(rollout=0, allowlist=["u1"]), "u1", {})
        self.assertTrue(r["enabled"])
        self.assertEqual(r["reason"], "allowlist")

    def test_targeting_equals_and_in(self):
        rules = [{"attribute": "country", "operator": "equals", "value": "BD"},
                 {"attribute": "plan", "operator": "in", "value": ["pro", "team"]}]
        f = flag(rollout=0, rules=rules)
        self.assertEqual(app.evaluate_flag(f, "u1", {"country": "BD"})["reason"],
                         "targeting")
        self.assertEqual(app.evaluate_flag(f, "u1", {"plan": "team"})["reason"],
                         "targeting")
        r = app.evaluate_flag(f, "u1", {"country": "US", "plan": "free"})
        self.assertFalse(r["enabled"])
        self.assertEqual(r["reason"], "off")
        # Missing attribute never matches a rule.
        self.assertFalse(app.evaluate_flag(f, "u1", {})["enabled"])


class StoreTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.store = app.Store(self.path)

    def tearDown(self):
        self.store.conn.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.path + suffix):
                os.remove(self.path + suffix)

    def test_create_defaults_and_duplicate_conflict(self):
        f = self.store.create("new-ui", app.validate_fields({}))
        self.assertEqual((f["version"], f["rollout_percent"], f["enabled"]),
                         (1, 0, True))
        with self.assertRaises(app.ApiError) as ctx:
            self.store.create("new-ui", app.validate_fields({}))
        self.assertEqual(ctx.exception.status, 409)

    def test_optimistic_concurrency_stale_version_409(self):
        self.store.create("new-ui", app.validate_fields({"rollout_percent": 10}))
        updated = self.store.update("new-ui", {"rollout_percent": 20}, 1)
        self.assertEqual((updated["version"], updated["rollout_percent"]), (2, 20))
        with self.assertRaises(app.ApiError) as ctx:  # replaying version 1
            self.store.update("new-ui", {"rollout_percent": 99}, 1)
        self.assertEqual(ctx.exception.status, 409)
        # The stale write did not land: no lost update.
        self.assertEqual(self.store.get("new-ui")["rollout_percent"], 20)

    def test_update_unknown_flag_404_and_history_kept(self):
        with self.assertRaises(app.ApiError) as ctx:
            self.store.update("nope", {"rollout_percent": 1}, 1)
        self.assertEqual(ctx.exception.status, 404)
        self.store.create("new-ui", app.validate_fields({}))
        self.store.update("new-ui", {"enabled": False}, 1)
        history = self.store.history("new-ui")
        self.assertEqual([h["version"] for h in history], [1, 2])
        self.assertFalse(history[-1]["snapshot"]["enabled"])

    def test_bulk_evaluate_all_and_subset_and_unknown(self):
        self.store.create("a-flag", app.validate_fields({"rollout_percent": 100}))
        self.store.create("b-flag", app.validate_fields({"enabled": False}))
        all_results = self.store.evaluate("u1", {})
        self.assertEqual(set(all_results), {"a-flag", "b-flag"})
        self.assertTrue(all_results["a-flag"]["enabled"])
        subset = self.store.evaluate("u1", {}, ["b-flag", "ghost"])
        self.assertEqual(set(subset), {"b-flag", "ghost"})
        self.assertEqual(subset["ghost"]["reason"], "not_found")
        self.assertFalse(subset["ghost"]["enabled"])

    def test_validation_errors(self):
        bad = [
            lambda: app.validate_key("Bad Key!"),
            lambda: app.validate_key(""),
            lambda: app.validate_fields({"rollout_percent": 101}),
            lambda: app.validate_fields({"rollout_percent": -1}),
            lambda: app.validate_fields({"rollout_percent": True}),
            lambda: app.validate_fields({"enabled": "yes"}),
            lambda: app.validate_fields({"allowlist": [1]}),
            lambda: app.validate_fields({"rules": [{"attribute": "plan",
                                                     "operator": "contains",
                                                     "value": "pro"}]}),
            lambda: app.validate_fields({"rules": [{"attribute": "plan",
                                                     "operator": "in",
                                                     "value": "pro"}]}),
            lambda: app.validate_fields({"rules": [{"operator": "equals",
                                                     "value": 1}]}),
            lambda: app.validate_context("", {}),
            lambda: app.validate_context("u1", {"plan": ["pro"]}),
        ]
        for fn in bad:
            with self.assertRaises(app.ApiError) as ctx:
                fn()
            self.assertEqual(ctx.exception.status, 400)

    def test_concurrent_updates_only_one_wins(self):
        self.store.create("new-ui", app.validate_fields({}))
        outcomes = []

        def attempt(n):
            try:
                self.store.update("new-ui", {"rollout_percent": n}, 1)
                outcomes.append("ok")
            except app.ApiError as e:
                outcomes.append(e.status)

        threads = [threading.Thread(target=attempt, args=(n,)) for n in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count(409), 9)
        self.assertEqual(self.store.get("new-ui")["version"], 2)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fd, cls.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        cls.store = app.Store(cls.path)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(cls.store))
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.store.conn.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(cls.path + suffix):
                os.remove(cls.path + suffix)

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_health_and_full_flow(self):
        status, body = self.call("GET", "/health")
        self.assertEqual((status, body), (200, {"status": "ok"}))

        status, created = self.call("POST", "/flags", {
            "key": "checkout-v2", "rollout_percent": 0,
            "rules": [{"attribute": "country", "operator": "equals", "value": "BD"}],
            "allowlist": ["u-admin"]})
        self.assertEqual(status, 201)
        self.assertEqual(created["version"], 1)

        status, body = self.call("POST", "/evaluate",
                                 {"user_id": "u1", "attributes": {"country": "BD"}})
        self.assertEqual(status, 200)
        self.assertEqual(body["results"]["checkout-v2"]["reason"], "targeting")

        status, body = self.call("GET", "/flags/checkout-v2/evaluate?user_id=u-admin")
        self.assertEqual(body["reason"], "allowlist")

        # Stale update -> 409; fresh update -> version 2.
        status, _ = self.call("PUT", "/flags/checkout-v2",
                              {"expected_version": 99, "rollout_percent": 50})
        self.assertEqual(status, 409)
        status, body = self.call("PUT", "/flags/checkout-v2",
                                 {"expected_version": 1, "rollout_percent": 50})
        self.assertEqual((status, body["version"]), (200, 2))

    def test_http_errors(self):
        self.assertEqual(self.call("GET", "/flags/ghost")[0], 404)
        self.assertEqual(self.call("POST", "/flags",
                                   {"key": "x", "rollout_percent": 500})[0], 400)
        self.assertEqual(self.call("POST", "/evaluate", {"attributes": {}})[0], 400)
        self.assertEqual(self.call("PUT", "/flags/ghost",
                                   {"rollout_percent": 1})[0], 400)  # no version
        status, body = self.call("GET", "/flags/ghost/evaluate?user_id=u1")
        self.assertEqual((status, body["reason"]), (200, "not_found"))


if __name__ == "__main__":
    unittest.main()
