import sys
import types
import unittest
from unittest.mock import patch

database = types.ModuleType("util.db")
database.db_pool = None
sys.modules["util.db"] = database

from flask import Flask, g
from blueprints import api


class Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class Pool:
    def __init__(self):
        self.instances = []
        self.statements = []

    def connection(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params=None):
        self.statements.append((query, params))
        if "FROM problem" in query:
            return Result({"instance_type": "private", "is_visible": True})
        if "SELECT * FROM instance" in query:
            matches = [row for row in self.instances if row["user_id"] == params[0] and row["problem_id"] == params[1]]
            return Result(matches[-1] if matches else None)
        if "COUNT(*)" in query:
            count = sum(row["user_id"] == params[0] and row["status"] in ("pending", "running") for row in self.instances)
            return Result({"cnt": count})
        if query.startswith("INSERT INTO instance"):
            self.instances.append({"user_id": params[0], "problem_id": params[1], "status": "pending"})
            return Result()
        return Result()


class InstanceQuotaTest(unittest.TestCase):
    def test_pending_instances_reserve_quota_and_use_player_lock(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.config["PLAYER_MAX_CONTAINER_NUM"] = "1"
        app.add_url_rule("/problem/<int:pid>", "problem.show_problem_detail", lambda pid: "")
        pool = Pool()
        with app.test_request_context("/api/launch_instance/1"), patch.object(api, "db_pool", pool):
            g.user = {"id": 7, "is_admin": False}
            api.launch_instance(1)
            api.launch_instance(2)
        self.assertEqual(len(pool.instances), 1)
        self.assertEqual(pool.instances[0]["status"], "pending")
        self.assertTrue(any("pg_advisory_xact_lock" in query for query, _ in pool.statements))
        self.assertTrue(any("status IN ('pending', 'running')" in query for query, _ in pool.statements))

    def test_same_pending_problem_does_not_create_another_request(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.config["PLAYER_MAX_CONTAINER_NUM"] = "2"
        app.add_url_rule("/problem/<int:pid>", "problem.show_problem_detail", lambda pid: "")
        pool = Pool()
        with app.test_request_context("/api/launch_instance/1"), patch.object(api, "db_pool", pool):
            g.user = {"id": 7, "is_admin": False}
            api.launch_instance(1)
            api.launch_instance(1)
        self.assertEqual(len(pool.instances), 1)


if __name__ == "__main__":
    unittest.main()
