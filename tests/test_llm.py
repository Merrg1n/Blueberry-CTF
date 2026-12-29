import io
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import zstandard

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "web"))
work = tempfile.TemporaryDirectory()
directory = Path(work.name)
audit = directory / "audit"
audit.mkdir()
providers = directory / "providers.json"
os.environ.setdefault("LLM_AUDIT_READER_PASSWORD", "test-reader")
os.environ.update(SECRET_KEY=secrets.token_hex(), LLM_SIGNING_KEY=secrets.token_hex(),
                  LLM_PUBLIC_URL="https://llm.example.invalid", LLM_AUDIT_DIR=str(audit),
                  LLM_PROVIDERS=str(providers))
database = MagicMock()
sys.modules["util.db"] = database
from app import app
from util import llm_audit
from util.refresh_config import refresh_config
unittest.addModuleCleanup(llm_audit.pool.close)

connection = database.db_pool.connection.return_value.__enter__.return_value
app.config.update(TESTING=True, SITE_NAME="Test", USE_GRAVATAR="yes", PLAYER_MAX_CONTAINER_NUM=2)
key = secrets.token_urlsafe(32)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path not in ("/v1/chat/completions", "/v1/responses", "/v1/messages") or self.headers.get("Authorization") != "Bearer " + key:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for text in ["mock ", "answer", key]:
            data = json.dumps({"choices": [{"delta": {"content": text}}]})
            self.wfile.write(f"data: {data}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


class WebTests(unittest.TestCase):
    def setUp(self):
        instance = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(app, "instance_path", instance))
        providers.write_bytes((root / "llm-gateway" / "providers.json").read_bytes())
        self.client = app.test_client()
        self.player = {"id": 17, "username": "player", "is_admin": False, "email": "p@example.invalid"}
        connection.execute.reset_mock()
        connection.execute.return_value.fetchone.return_value = self.player
        self.addCleanup(app.config.update, LLM_PUBLIC_URL=app.config["LLM_PUBLIC_URL"])
        app.config.update(START_TIME=None, END_TIME=None)
        with self.client.session_transaction() as session:
            session["user_id"] = 17

    def add_url(self, url):
        return self.client.post("/user/llm", data={"ack": "yes", "api_url": url}, follow_redirects=True)

    def test_notice(self):
        self.assertEqual(app.test_client().get("/user/llm").status_code, 302)
        page = self.client.get("/user/llm")
        self.assertEqual(page.status_code, 200)
        self.assertIn("比赛审计说明", page.text)
        self.assertNotIn("明文", page.text)
        self.assertIn('name="api_url"', page.text)
        self.assertIn('id="provider_url"', page.text)
        self.assertIn("DeepSeek", page.text)
        self.assertIn('value="https://api.deepseek.com/v1"', page.text)
        self.assertNotIn("/llm/deepseek/", page.text)
        self.assertNotIn("npmmirror", page.text)
        self.assertNotIn("gravatar.pion1eer", page.text)
        url = "https://api.deepseek.com/v1"
        self.assertEqual(self.client.post("/user/llm", data={"api_url": url}).status_code, 403)
        self.assertEqual(self.client.get("/admin/llm").status_code, 403)
        access = self.add_url(url)
        self.assertEqual(access.status_code, 200)
        self.assertEqual([r.status_code for r in access.history], [303])
        self.assertNotIn("明文", access.text)
        self.assertIn("/llm/deepseek/17.", access.text)
        self.assertEqual(access.text.count("https://llm.example.invalid/llm/"), 1)
        self.assertIn("no-store", access.headers["Cache-Control"])
        self.assertEqual(access.headers["Referrer-Policy"], "no-referrer")
        app.config.update(END_TIME=datetime.now() - timedelta(days=1))
        self.assertEqual(self.add_url(url).status_code, 403)

    def test_contest_calendar(self):
        def configure(start, end):
            connection.execute.return_value.fetchall.return_value = [
                {"config_key": "start_time", "config_value": start},
                {"config_key": "end_time", "config_value": end},
            ]
            with app.app_context():
                refresh_config()

        configure("December 5, 2026 9:05", "December 5, 2026 14:00")
        start = datetime(2026, 12, 5, 9, 5)
        end = datetime(2026, 12, 5, 14)
        self.assertEqual(app.config["START_TIME"], start)
        self.assertEqual(app.config["END_TIME"], end)
        url = "https://api.deepseek.com/v1"
        with patch("blueprints.problem.datetime") as clock:
            clock.now.return_value = start - timedelta(seconds=1)
            self.assertEqual(self.client.get("/problem/").status_code, 425)
        with patch("blueprints.llm.time") as clock:
            before = int(start.timestamp()) - 60
            clock.time.return_value = before
            self.assertIn('name="api_url"', self.client.get("/user/llm").text)
            self.assertEqual(self.client.post("/user/llm", data={"api_url": url}).status_code, 403)
            page = self.add_url(url)
            self.assertEqual(page.status_code, 200)
            address = re.search(r'id="deepseek" readonly value="([^"]+)"', page.text)[1]
            self.assertIn(f"/17.{before}.{int(end.timestamp())}-", address)
            clock.time.return_value = start.timestamp()
            self.assertIn(address, self.client.get("/user/llm").text)
            self.assertIn(f"/17.{int(start.timestamp())}.{int(end.timestamp())}-", self.add_url(url).text)
            clock.time.return_value = end.timestamp()
            self.assertEqual(self.add_url(url).status_code, 403)
            closed = self.client.get("/user/llm").text
            self.assertNotIn('name="api_url"', closed)
            self.assertNotIn("/llm/deepseek/", closed)

        configure("December 5, 2026 9:05 AM", "December 5, 2026 2:00 PM")
        self.assertEqual(app.config["START_TIME"], start)
        self.assertEqual(app.config["END_TIME"], end)
        configure("", "invalid")
        self.assertIsNone(app.config["START_TIME"])
        self.assertIsNone(app.config["END_TIME"])

    def test_saved_addresses(self):
        page = self.add_url("https://api.deepseek.com/v1")
        first = re.search(r'id="deepseek" readonly value="([^"]+)"', page.text)[1]
        self.add_url("https://open.bigmodel.cn/api/paas/v4")
        browser = app.test_client()
        with browser.session_transaction() as session:
            session["user_id"] = 17
        with patch("blueprints.llm.time.time", return_value=time.time() + 60):
            page = browser.get("/user/llm")
        self.assertEqual(page.text.count(first), 1)
        self.assertIn("/llm/glm/17.", page.text)
        self.assertIn(first, self.add_url("https://unknown.example.invalid").text)
        with browser.session_transaction() as session:
            session["user_id"] = 18
        self.player["id"] = 18
        other = browser.get("/user/llm")
        self.assertEqual(other.status_code, 200)
        self.assertNotIn("https://llm.example.invalid/llm/", other.text)

    def test_address_write_failure(self):
        self.add_url("https://api.deepseek.com/v1")
        with patch("blueprints.llm.os.replace", side_effect=PermissionError), self.assertLogs(app.logger, "ERROR"):
            page = self.add_url("https://api.moonshot.cn/v1")
        self.assertEqual(page.status_code, 503)
        self.assertIn("保存失败", page.text)
        self.assertIn("/llm/deepseek/17.", page.text)
        self.assertNotIn("/llm/kimi/", page.text)
        self.assertEqual(len(list((Path(app.instance_path) / "llm").iterdir())), 1)

    def test_expired_address(self):
        url = "https://api.deepseek.com/v1"
        page = self.add_url(url)
        first = re.search(r'id="deepseek" readonly value="([^"]+)"', page.text)[1]
        with patch("blueprints.llm.time.time", return_value=time.time() + 12 * 3600 + 1):
            page = self.client.get("/user/llm")
            self.assertEqual(page.status_code, 200)
            self.assertIn("已过期", page.text)
            self.assertNotIn("/llm/deepseek/", page.text)
            renewed = self.add_url(url)
            self.assertIn("/llm/deepseek/17.", renewed.text)
            self.assertNotIn(first, renewed.text)

    def test_provider_options(self):
        visible = "https://client.example.invalid/v1"
        fallback = "https://fallback.example.invalid/v1"
        conflict = "https://shared.example.invalid/v1"
        mock = {"name": "Mock", "base": "https://internal.example.invalid/v1", "routes": ["models"]}
        providers.write_text(json.dumps({
            "demo": dict(mock, urls=[visible, conflict, "http://bad.example.invalid"]),
            "second": dict(mock, urls=[conflict + "/"]),
            "disabled": dict(mock, urls=[]),
            "default": dict(mock, base=fallback),
        }))
        page = self.client.get("/user/llm")
        options = re.findall(r'<option[^>]*value="([^"]+)"', page.text)
        self.assertCountEqual(options, [visible, fallback])
        self.assertNotIn(mock["base"], page.text)
        self.assertEqual(self.add_url(conflict).status_code, 400)
        self.assertIn("/llm/demo/17.", self.add_url(visible).text)

    def test_http_gateway(self):
        app.config["LLM_PUBLIC_URL"] = "http://192.168.10.20:8080"
        self.assertIn("明文", self.client.get("/user/llm").text)
        self.assertEqual(self.add_url("http://api.deepseek.com/v1").status_code, 400)
        page = self.add_url("https://api.deepseek.com/v1")
        self.assertEqual(page.status_code, 200)
        self.assertIn("明文", page.text)
        self.assertIn('readonly value="http://192.168.10.20:8080/llm/deepseek/17.', page.text)

    def test_invalid_gateway_origin(self):
        for origin in [
            "ftp://gateway", "http://:8080", "http://user:pass@gateway", "https://gateway/path",
            "http://gateway?q=1", "https://gateway#fragment", "http://[bad", "http://gateway:",
            "http://gateway:0", "https://gateway:65536", "http://gateway:bad",
        ]:
            with self.subTest(origin=origin):
                app.config["LLM_PUBLIC_URL"] = origin
                self.assertEqual(self.add_url("https://api.deepseek.com/v1").status_code, 503)

    def test_provider_urls(self):
        added = set()
        for url, name, suffix in [
            (" https://API.DEEPSEEK.COM:443/v1/ ", "deepseek", "/v1"),
            ("https://api.deepseek.com", "deepseek", "/v1"),
            ("https://api.deepseek.com/anthropic", "deepseek-anthropic", ""),
            ("https://api.deepseek.com/anthropic/v1/", "deepseek-anthropic", ""),
            ("https://open.bigmodel.cn/api/paas/v4", "glm", "/v1"),
        ]:
            with self.subTest(url=url):
                page = self.add_url(url)
                self.assertEqual(page.status_code, 200)
                self.assertRegex(page.text, rf'/llm/{name}/17\.\d+\.\d+-[a-f0-9]{{64}}{suffix}"')
                added.add(name)
                self.assertEqual(page.text.count("https://llm.example.invalid/llm/"), len(added))

    def test_rejected_urls(self):
        self.assertEqual(self.client.post("/user/llm", data={"ack": "yes"}).status_code, 400)
        for url in [
            "", "http://api.deepseek.com/v1", "https://[bad", "https://api.deepseek.com:99999/v1",
            "https://api.deepseek.com:8443/v1", "https://api.deepseek.com.example.org/v1",
            "https://private-key@api.deepseek.com/v1", "https://api.deepseek.com/v1?key=private-key",
            "https://api.deepseek.com/v1#private-key", "https://api.deepseek.com/v1/chat/completions",
            "https://api.deepseek.com/V1", "https://api.deepseek.com/v1/../v1",
        ]:
            with self.subTest(url=url):
                page = self.add_url(url)
                self.assertEqual(page.status_code, 400)
                self.assertIn('role="alert"', page.text)
                self.assertNotIn("private-key", page.text)
                self.assertNotIn("https://llm.example.invalid/llm/", page.text)

    def test_allowlist_changes(self):
        url = "https://test.example.invalid:9443/compat/v1"
        mock = {"name": "Mock", "base": url, "routes": ["models"]}
        self.assertEqual(self.add_url(url).status_code, 400)
        providers.write_text(json.dumps({"demo": mock}))
        self.assertIn("/llm/demo/17.", self.add_url(url).text)
        providers.write_text(json.dumps({"demo": mock, "other": mock}))
        self.assertEqual(self.add_url(url).status_code, 400)
        providers.write_text(json.dumps({"demo": dict(mock, urls=[])}))
        self.assertEqual(self.add_url(url).status_code, 400)

    def test_instance_limit(self):
        self.player.update(instance_type="private", is_visible=True)
        for size in (1, 2):
            connection.execute.reset_mock()
            connection.execute.return_value.fetchall.return_value = [{"problem_id": i} for i in range(size)]
            self.assertEqual(self.client.get("/api/launch_instance/9").status_code, 302)
            queries = [call.args[0] for call in connection.execute.call_args_list]
            self.assertTrue(any("FOR UPDATE" in sql for sql in queries))
            self.assertTrue(any("'pending', 'running'" in sql for sql in queries))
            self.assertEqual(any("INSERT INTO instance" in sql for sql in queries), size < 2)

    def start_gateway(self):
        if not os.environ.get("TEST_GATEWAY"):
            self.skipTest("Requires gateway, test certificate and isolated PostgreSQL database")
        app.config["LLM_PUBLIC_URL"] = "http://127.0.0.1:11453"
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(upstream.server_close)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(os.environ["SSL_CERT_FILE"], os.environ["TEST_TLS_KEY"])
        upstream.socket = tls.wrap_socket(upstream.socket, server_side=True)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        target = f"https://127.0.0.1:{upstream.server_port}/v1"
        client_url = "https://client.example.invalid/v1"
        providers.write_text(json.dumps({
            "local-mock": {"name": "Mock", "base": target, "urls": [client_url], "routes": ["chat/completions", "responses", "messages"]}
        }))
        gateway = subprocess.Popen([os.environ["TEST_GATEWAY"]], cwd=directory)
        self.addCleanup(gateway.wait, 5)
        self.addCleanup(gateway.terminate)
        for _ in range(100):
            try:
                with urlopen("http://127.0.0.1:11453/healthz", timeout=1) as resp:
                    self.assertEqual(resp.status, 204)
                    break
            except OSError:
                time.sleep(0.03)
        else:
            self.fail("Gateway failed to start")
        self.assertEqual(self.add_url(target).status_code, 400)
        page = self.add_url(client_url)
        self.assertEqual(page.status_code, 200)
        page = self.client.get("/user/llm")
        self.assertNotIn(target, page.text)
        url = re.search(r'id="local-mock" readonly value="([^"]+)"', page.text)[1] + "/v1"
        self.assertTrue(url.startswith(f"http://127.0.0.1:11453/llm/local-mock/{self.player['id']}."))
        return url

    def send(self, url, body, route="chat/completions"):
        req = Request(url + "/" + route, data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with urlopen(req, timeout=10) as response:
            self.assertIn(key, response.read().decode())

    def test_signed_url_to_admin_replay(self):
        now = datetime.now()
        app.config.update(START_TIME=now + timedelta(hours=1), END_TIME=now + timedelta(hours=4))
        url = self.start_gateway()
        body = {"model": "demo", "stream": True,
                "messages": [{"role": "user", "content": "<script>unsafe()</script> 中文 " + key},
                             {"role": "tool", "content": "tool result"}]}
        self.send(url, body)
        name, = (audit / "17").glob("*.jsonl.zst")
        detail = "/admin/llm/17/" + name.name.removesuffix(".jsonl.zst")
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(detail + "?download=1").status_code, 403)
        self.player["is_admin"] = True
        self.assertIn(detail, self.client.get("/admin/llm?uid=17&provider=local-mock").text)
        self.assertNotIn(detail, self.client.get("/admin/llm?uid=18").text)
        rendered = self.client.get(detail)
        self.assertIn("mock answer", rendered.text)
        self.assertIn("tool result", rendered.text)
        self.assertIn("中文", rendered.text)
        self.assertNotIn("<script>unsafe()", rendered.text)
        self.assertNotIn(key, rendered.text)
        with self.client.get(detail+"?download=1") as file:
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(file.data)) as stream:
                raw = stream.read().decode()
        self.assertIn("[DONE]", raw)
        self.assertNotIn(key, raw)
        self.assertNotIn(urlsplit(url).path, raw)
        self.assertEqual(self.client.get("/admin/llm/17/nope").status_code, 404)

    def test_concurrent_branches(self):
        uid = secrets.randbelow(1000000000) + 1000
        self.player.update(id=uid, is_admin=True)
        url = self.start_gateway()
        root_msg = {"role": "user", "content": "shared"}
        tool = {"type": "function", "function": {"name": "check"}}
        base = {"model": "demo", "messages": [root_msg], "tools": [tool]}
        self.send(url, base)
        docs = []
        for i in range(4):
            branch = str(i % 2)
            messages = [{"role": "system", "content": str(i)}, root_msg,
                        {"role": "assistant", "tool_calls": [{"id": branch, "function": {"name": "check"}}]},
                        {"role": "developer", "content": "time " + str(i)},
                        {"role": "tool", "tool_call_id": branch, "content": "result"}]
            docs.append(dict(base, messages=messages, temperature=i/10, system=str(i),
                             tools=[tool] if i < 2 else []))
        with ThreadPoolExecutor(4) as executor:
            list(executor.map(lambda doc: self.send(url, doc), docs))
        self.send(url, docs[0])
        with llm_audit.pool.connection() as conn:
            counts = conn.execute("""
                SELECT (SELECT count(*) FROM audit.nodes WHERE uid = %s) AS nodes,
                       (SELECT count(*) FROM audit.messages WHERE uid = %s) AS messages
            """, [uid, uid]).fetchone()
            self.assertEqual(counts, {"nodes": 5, "messages": 5})
            rows = conn.execute("SELECT id FROM audit.requests WHERE uid = %s", [uid]).fetchall()
            records = [llm_audit.get_record(conn, uid, row["id"]) for row in rows]
            self.assertCountEqual([llm_audit.restore(conn, r) for r in records], [base, *docs, docs[0]])
            branches, _ = llm_audit.related(conn, records[0], 1, True)
            self.assertEqual(sorted(row["attempts"] for row in branches), [2, 3])
            self.assertTrue(all(r["state"] == "complete" and r["status"] == 200 for r in records))
        conversations, _ = llm_audit.list_records(uid, "", 1, True)
        self.assertEqual([row["attempts"] for row in conversations], [6])
        detail = f"/admin/llm/{uid}/{conversations[0]['id']}"
        self.assertEqual(self.client.get(detail.replace(f"/{uid}/", "/1/")).status_code, 404)
        rendered = self.client.get(detail).text
        self.assertIn("tool_call_id", rendered)
        self.assertIn("此处有分支", rendered)
        for row in rows:
            self.assertIn(row["id"], self.client.get(detail + "?view=requests").text)
        self.player["id"] += 1
        self.send(self.add_url_for_mock(), base)
        with llm_audit.pool.connection() as conn:
            count = conn.execute("SELECT count(*) AS n FROM audit.nodes WHERE uid = %s", [uid + 1]).fetchone()
            self.assertEqual(count["n"], 1)

    def add_url_for_mock(self):
        page = self.add_url("https://client.example.invalid/v1")
        return re.search(r'id="local-mock" readonly value="([^"]+)"', page.text)[1] + "/v1"

    def test_rewritten_history_and_inputs(self):
        uid = secrets.randbelow(1000000000) + 1000
        self.player.update(id=uid, is_admin=True)
        url = self.start_gateway()
        messages = [{"role": "user", "content": str(i)} for i in range(200)]
        rewritten = [*messages[:20], {"role": "assistant", "content": "rewrite"}, *messages[21:]]
        docs = [
            {"model": "demo", "messages": messages},
            {"model": "demo", "messages": rewritten},
            {"model": "demo", "messages": [messages[0], *messages[150:]]},
            {"model": "demo", "messages": [{"role": "system", "content": "common"}]},
            {"model": "demo", "messages": [{"role": "system", "content": "common"}]},
            {"model": "demo", "input": "scalar", "instructions": "instruction", "tools": None},
            {"model": "demo", "input": [{"type": "function_call", "call_id": "c1", "arguments": "{}"},
                                        {"type": "function_call_output", "call_id": "c1", "output": "done"}]},
            {"model": "demo", "system": "anthropic", "messages": [
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c2", "content": "done"}]}]},
            {"model": "demo", "messages": [*rewritten, {"role": "user", "content": "continue"}]},
        ]
        for doc in docs:
            self.send(url, doc, "responses" if "input" in doc else "messages")
        with llm_audit.pool.connection() as conn:
            rows = conn.execute("SELECT id FROM audit.requests WHERE uid = %s ORDER BY started_at", [uid]).fetchall()
            records = [llm_audit.get_record(conn, uid, row["id"]) for row in rows]
            self.assertEqual([llm_audit.restore(conn, r) for r in records], docs)
            self.assertEqual(len(records[1]["tail"]), 180)
            self.assertNotEqual(records[3]["root"], records[4]["root"])
            count = conn.execute("SELECT count(*) AS n FROM audit.nodes WHERE uid = %s", [uid]).fetchone()
            self.assertEqual(count["n"], 254)
            branches, _ = llm_audit.related(conn, records[0], 1, True)
            self.assertEqual(len(branches), 3)
            self.assertIn(records[-1]["id"], {row["id"] for row in branches})

    def test_interleaved_agents(self):
        uid = secrets.randbelow(1000000000) + 1000
        self.player.update(id=uid, is_admin=True)
        url = self.start_gateway()
        rounds = 30

        def agent(branch):
            history = [{"role": "user", "content": "task"}]
            for turn in range(rounds):
                call_id = f"{branch}-{turn}"
                history.extend([
                    {"role": "assistant", "tool_calls": [{"id": call_id, "function": {"name": "read"}}]},
                    {"role": "tool", "tool_call_id": call_id, "content": "output " + str(turn)},
                ])
                doc = {"model": "demo", "messages": [{"role": "system", "content": call_id}, *history],
                       "tools": [{"type": "function", "function": {"name": "read", "description": str(turn % 2)}}]}
                self.send(url, doc)
            return doc

        with ThreadPoolExecutor(2) as executor:
            expected = list(executor.map(agent, ("left", "right")))
        conversations, more = llm_audit.list_records(uid, "", 1, True)
        self.assertFalse(more)
        self.assertEqual([row["attempts"] for row in conversations], [2 * rounds])
        rows, more = llm_audit.list_records(uid, "local-mock", 1, False)
        self.assertTrue(more)
        rest, more = llm_audit.list_records(uid, "local-mock", 2, False)
        self.assertFalse(more)
        self.assertEqual(len({row["id"] for row in rows + rest}), rounds * 2)
        with llm_audit.pool.connection() as conn:
            record = llm_audit.get_record(conn, uid, conversations[0]["id"])
            branches, _ = llm_audit.related(conn, record, 1, True)
            self.assertEqual(len(branches), 2)
            tips = [llm_audit.get_record(conn, uid, row["id"]) for row in branches]
            self.assertCountEqual([llm_audit.restore(conn, tip) for tip in tips], expected)
            nodes = conn.execute("SELECT count(*) AS n FROM audit.nodes WHERE uid = %s", [uid]).fetchone()
            self.assertEqual(nodes["n"], 1 + 4 * rounds)
            configs = conn.execute("SELECT count(DISTINCT tools) AS n FROM audit.requests WHERE uid = %s", [uid]).fetchone()
            self.assertEqual(configs["n"], 2)


if __name__ == "__main__":
    unittest.main()
