import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from flask import g, session

pool = MagicMock()
with patch.dict(sys.modules, {"util.db": MagicMock(db_pool=pool), "util.flag_check": MagicMock()}):
    from app import app
    from util import checks
    from blueprints import admin


class ChecksTest(unittest.TestCase):
    def setUp(self):
        pool.reset_mock()
        self.conn = pool.connection.return_value.__enter__.return_value
        self.conn.execute.side_effect = None
        self.conn.execute.return_value.fetchone.return_value = None
        now = datetime.now()
        app.config.update(TESTING=True, SECRET_KEY="test", START_TIME=now - timedelta(hours=1),
                          END_TIME=now + timedelta(hours=1), USE_LOCAL_RESOURCES="yes",
                          USE_GRAVATAR="no", CHECKS=",".join(checks.OPTIONS))
        self.user = {"id": 2, "username": "Alice", "is_admin": False}
        ctx = app.test_request_context("/", headers={"User-Agent": "browser"})
        ctx.push()
        self.addCleanup(ctx.pop)
        g.user = self.user
        g.is_admin = False

    def test_disabled_and_contest_window(self):
        for changes in ({"CHECKS": ""}, {"CHECKS": "login", "START_TIME": None},
                        {"START_TIME": datetime.now() + timedelta(minutes=3)},
                        {"END_TIME": datetime.now() - timedelta(seconds=1)}):
            with patch.dict(app.config, changes):
                self.assertFalse(checks.active())
                checks.record("login")
        g.user["is_admin"] = g.is_admin = True
        self.assertFalse(checks.monitor_page())
        checks.record("login")
        pool.connection.assert_not_called()

    def test_independent_logging(self):
        for key in ("login", "visit", "download", "submit"):
            app.config["CHECKS"] = key
            self.assertFalse(checks.monitor_page()["check_session"])
            self.conn.reset_mock()
            for event in ("login", "visit", "download", "submit"):
                checks.record(event)
            self.assertEqual(self.conn.execute.call_count, 2)
            args = self.conn.execute.call_args.args[1]
            self.assertEqual(args[3], key)
            self.assertEqual(args[5], "browser" if key == "login" else None)
            self.assertFalse(args[-1])

    def test_exact_window(self):
        start, end = app.config["START_TIME"], app.config["END_TIME"]
        with patch.object(checks, "datetime") as clock:
            clock.now.return_value = start - timedelta(seconds=2)
            self.assertFalse(checks.active())
            self.assertGreaterEqual(checks.monitor_page()["check_delay"], 2000)
            clock.now.return_value = start
            self.assertEqual(checks.active(), set(checks.OPTIONS))
            self.assertEqual(checks.monitor_page()["check_delay"], 100)
            clock.now.return_value = end
            self.assertFalse(checks.active())
            self.assertFalse(checks.monitor_page())
        app.config.update(START_TIME=end, END_TIME=start)
        self.assertFalse(checks.monitor_page())

    def test_cookie_and_contest_boundaries(self):
        first = checks.monitor_page()["check_session"]
        self.assertEqual(checks.monitor_page()["check_session"], first)
        digest = checks.digest("a" * 32)
        session.clear()
        self.assertNotEqual(checks.monitor_page()["check_session"], first)
        self.assertEqual(checks.digest("a" * 32), digest)
        app.config["START_TIME"] += timedelta(minutes=1)
        self.assertNotEqual(checks.digest("a" * 32), digest)

    def test_report_during_shutdown(self):
        client = self.client()
        headers = {"X-Check": "test-id"}
        with patch.object(checks, "receive") as receive:
            for config in ({"CHECKS": ""}, {"END_TIME": datetime.now()}, {"CHECKS": "visit,login"}):
                with patch.dict(app.config, config):
                    response = client.post("/api/check/report", headers=headers, json={"round": 1})
                    self.assertEqual(response.status_code, 204)
            receive.assert_not_called()

    def test_report_limits(self):
        client = self.client()
        headers = {"X-Check": "test-id"}
        with patch.object(checks, "receive", return_value=False) as receive:
            for number in (0, -1, 1.5, "1", 2**63):
                self.assertEqual(client.post("/api/check/report", headers=headers,
                                             json={"round": number}).status_code, 400)
            for data in ({"fingerprint": "a" * 33}, {"probes": ["failed", "timeout", "other"]},
                         {"fingerprint": "a" * 1024}):
                self.assertEqual(client.post("/api/check/report", headers=headers,
                                             json={"round": 1, **data}).status_code, 400)
            receive.assert_not_called()
            self.assertEqual(client.post("/api/check/report", headers=headers,
                                         json={"round": 2**63 - 1}).status_code, 409)

    def test_admin_and_stale_page(self):
        client = self.client()
        for is_admin, key in ((False, "previous"), (True, "test-id")):
            self.user["is_admin"] = is_admin
            with patch.object(checks, "issue") as issue:
                response = client.post("/api/check/next", headers={"X-Check": key}, json={})
                self.assertEqual(response.status_code, 403)
                issue.assert_not_called()

    def test_report_and_duplicate(self):
        fetch = self.conn.execute.return_value.fetchone
        fetch.side_effect = [{"id": 7}, None, {"wait": 12000}, {"created": datetime.now(), "fingerprint": "fp"}, None]
        self.addCleanup(setattr, fetch, "side_effect", None)
        flags = checks.POLL
        self.assertEqual(checks.issue(flags), {"round": 7, "options": sorted(flags), "sites": checks.PROBE_SITES})
        self.assertEqual(checks.issue(flags), {"wait": 12000})
        self.assertTrue(checks.receive(flags, 7, "a" * 32, ["verified", "failed", "timeout"]))
        update = self.conn.execute.call_args_list[-2].args[1]
        self.assertNotIn("a" * 32, update[0])
        self.assertEqual(update[1], ["pss.bdstatic.com verified", "img.alicdn.com failed",
                                     "storage.360buyimg.com timeout"])
        self.assertNotEqual(session["check_id"], update[-2])
        self.assertFalse(checks.receive(flags, 7, None, None))

    def test_probe_settings(self):
        self.conn.execute.return_value.fetchone.return_value = {"id": 7}
        self.assertEqual(checks.issue({"heartbeat"}), {"round": 7, "options": ["heartbeat"]})
        sites = checks.issue({"network"})["sites"]
        self.assertEqual(len(sites), 3)
        self.assertEqual(len(set(checks.PROBE_HOSTS)), 3)
        for site in sites:
            self.assertTrue(site["url"].startswith("https://"))
            self.assertRegex(site["integrity"], r"^sha256-[A-Za-z0-9+/]{43}=$")

    def test_probe_results(self):
        client = self.client()
        headers = {"X-Check": "test-id"}
        with patch.object(checks, "receive", return_value=True) as receive:
            for invalid in ("204", "unverified", "response", "200", 200, None, {}):
                response = client.post("/api/check/report", headers=headers,
                                       json={"round": 7, "probes": [invalid] * 3})
                self.assertEqual(response.status_code, 400)
            receive.assert_not_called()
            probes = ["verified", "verified", "interrupted"]
            response = client.post("/api/check/report", headers=headers, json={"round": 7, "probes": probes})
            self.assertEqual(response.status_code, 204)
            receive.assert_called_once_with(checks.POLL, 7, None, probes)

    def test_proxy_ip_and_non_null_fingerprint_lookup(self):
        checks.record("visit", problem=1)
        self.assertIn("fingerprint IS NOT NULL", self.conn.execute.call_args.args[0])
        client = self.client()
        self.conn.execute.return_value.fetchone.side_effect = [self.user, {"created": datetime.now(), "fingerprint": None}]
        self.addCleanup(setattr, self.conn.execute.return_value.fetchone, "side_effect", None)
        response = client.post("/api/check/report",
                               headers={"X-Check": "test-id", "X-Forwarded-For": "1.1.1.1, 203.0.113.5"},
                               json={"round": 7})
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.conn.execute.call_args.args[1][2], "203.0.113.5")

    def test_storage_failure(self):
        self.conn.execute.side_effect = RuntimeError()
        with self.assertLogs(app.logger, level="WARNING"):
            checks.record("submit", submit=2)
            self.assertIsNone(checks.issue(checks.POLL))

    def client(self):
        client = app.test_client()
        with client.session_transaction() as s:
            s.update(user_id=2, check_id="test-id")
        self.conn.execute.return_value.fetchone.return_value = self.user
        return client

    def test_permissions_and_report_validation(self):
        client = self.client()
        self.assertEqual(client.get("/admin/checks").status_code, 403)
        self.assertEqual(client.post("/api/check/next", json={}).status_code, 403)
        headers = {"X-Check": "test-id"}
        for data in ([], {}, {"round": True}, {"round": 2, "fingerprint": "bad"},
                     {"round": 2, "probes": ["response"]}):
            self.assertEqual(client.post("/api/check/report", json=data, headers=headers).status_code, 400)
        app.config["CHECKS"] = "heartbeat"
        with patch.object(checks, "receive", return_value=True) as report:
            response = client.post("/api/check/report", headers=headers,
                                   json={"round": 7, "fingerprint": "a" * 32, "probes": ["response"] * 3})
            self.assertEqual(response.status_code, 204)
            report.assert_called_once_with({"heartbeat"}, 7, None, None)
        app.config["CHECKS"] = ""
        self.assertEqual(client.post("/api/check/next", json={}, headers=headers).status_code, 204)

    def test_review_notes_and_pending_report(self):
        self.user.update(is_admin=True, name="check_event")
        client = self.client()
        flags = dict.fromkeys(checks.ALERTS | checks.NOTES, False)
        now = datetime.now()
        row = dict(flags, user_id=3, username="Player", last_poll=now, last_seen=now, submissions=0, paused=True)
        self.conn.execute.return_value.fetchall.return_value = [row]
        response = client.get("/admin/checks?filter=paused")
        self.assertIn(b"Player", response.data)
        self.assertEqual(row["alerts"], [])
        self.assertEqual(row["notes"], ["paused"])
        self.assertIn(b"No matching activity", client.get("/admin/checks?filter=network").data)
        poll = dict(kind="poll", session_id="test", created=now)
        fetch = self.conn.execute.return_value.fetchall
        fetch.side_effect = [[dict(poll, pending=True), dict(poll, pending=False),
                              dict(poll, received=now, probes=["a.example verified", "b.example timeout", "c.example failed"]),
                              dict(poll, received=now, probes=["a.example failed", "b.example timeout", "c.example interrupted"])], []]
        self.addCleanup(setattr, fetch, "side_effect", None)
        response = client.get("/admin/checks?uid=3")
        self.assertIn(b"Awaiting report", response.data)
        self.assertIn(b"No report", response.data)
        self.assertIn(b"Resources verified 1/3", response.data)
        self.assertIn(b"a.example verified", response.data)
        self.assertIn(b"Network access unconfirmed", response.data)

    def test_admin(self):
        self.user.update(is_admin=True, name="check_event")
        client = self.client()
        response = client.get("/admin/site")
        self.assertEqual(response.data.count(b'type="checkbox"'), 8)
        self.assertNotIn(b'js/checks.js', response.data)
        self.assertEqual(client.post("/admin/checks/settings").status_code, 403)
        with client.session_transaction() as s:
            token = s["checks_token"]
        with patch.object(admin, "refresh_config"):
            response = client.post("/admin/checks/settings", data={"token": token, "visit": "yes"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.conn.execute.call_args.args[1], ["visit"])
        self.conn.execute.return_value.fetchall.return_value = []
        self.assertEqual(client.get("/admin/checks").status_code, 200)
        self.assertEqual(client.get("/admin/checks?uid=2").status_code, 200)


if __name__ == "__main__":
    unittest.main()
