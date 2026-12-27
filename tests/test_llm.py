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
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import zstandard

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "web"))
work = tempfile.TemporaryDirectory()
directory = Path(work.name)
audit = directory / "audit"
audit.mkdir()
os.environ.update(SECRET_KEY=secrets.token_hex(), LLM_SIGNING_KEY=secrets.token_hex(),
                  LLM_PUBLIC_URL="https://llm.example.invalid", LLM_AUDIT_DIR=str(audit),
                  LLM_PROVIDERS=str(root / "llm-gateway" / "providers.json"))
database = MagicMock()
sys.modules["util.db"] = database
from app import app

connection = database.db_pool.connection.return_value.__enter__.return_value
app.config.update(TESTING=True, SITE_NAME="Test", USE_GRAVATAR="yes", PLAYER_MAX_CONTAINER_NUM=2)
key = secrets.token_urlsafe(32)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + key:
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
        self.client = app.test_client()
        self.player = {"id": 17, "username": "player", "is_admin": False, "email": "p@example.invalid"}
        connection.execute.reset_mock()
        connection.execute.return_value.fetchone.return_value = self.player
        app.config.update(START_TIME=None, END_TIME=None)
        with self.client.session_transaction() as session:
            session["user_id"] = 17

    def test_notice(self):
        self.assertEqual(app.test_client().get("/user/llm").status_code, 302)
        page = self.client.get("/user/llm")
        self.assertEqual(page.status_code, 200)
        self.assertIn("比赛审计说明", page.text)
        self.assertNotIn("/llm/deepseek/", page.text)
        self.assertNotIn("npmmirror", page.text)
        self.assertNotIn("gravatar.pion1eer", page.text)
        self.assertEqual(self.client.post("/user/llm").status_code, 403)
        self.assertEqual(self.client.get("/admin/llm").status_code, 403)
        access = self.client.post("/user/llm", data={"ack": "yes"})
        self.assertIn("/llm/deepseek/17.", access.text)
        self.assertIn("no-store", access.headers["Cache-Control"])
        self.assertEqual(access.headers["Referrer-Policy"], "no-referrer")
        for start, end in [(datetime.now()+timedelta(days=1), None), (None, datetime.now()-timedelta(days=1))]:
            app.config.update(START_TIME=start, END_TIME=end)
            self.assertEqual(self.client.post("/user/llm", data={"ack": "yes"}).status_code, 403)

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

    @unittest.skipUnless(os.environ.get("TEST_GATEWAY"), "Requires gateway binary and test certificate")
    def test_signed_url_to_admin_replay(self):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(upstream.server_close)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(os.environ["SSL_CERT_FILE"], os.environ["TEST_TLS_KEY"])
        upstream.socket = tls.wrap_socket(upstream.socket, server_side=True)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        (directory / "providers.json").write_text(json.dumps({
            "deepseek": {"base": f"https://127.0.0.1:{upstream.server_port}/v1", "routes": ["chat/completions"]}
        }))
        with subprocess.Popen([os.environ["TEST_GATEWAY"]], cwd=directory) as gateway:
            try:
                for _ in range(100):
                    try:
                        with urlopen("http://127.0.0.1:11453/healthz", timeout=1) as resp:
                            self.assertEqual(resp.status, 204)
                        break
                    except OSError:
                        time.sleep(0.03)
                else:
                    self.fail("Gateway failed to start")
                page = self.client.post("/user/llm", data={"ack": "yes"})
                path = urlsplit(re.search(r'id="deepseek" readonly value="([^"]+)"', page.text)[1]).path
                body = {"model": "demo", "stream": True,
                        "messages": [{"role": "user", "content": "<script>unsafe()</script> 中文 " + key},
                                     {"role": "tool", "content": "tool result"}]}
                req = Request("http://127.0.0.1:11453"+path+"/chat/completions", data=json.dumps(body).encode(),
                              headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
                with urlopen(req, timeout=5) as response:
                    self.assertIn(key, response.read().decode())
            finally:
                gateway.terminate()
        name, = (audit / "17").glob("*.jsonl.zst")
        detail = "/admin/llm/17/" + name.name
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(detail + "?download=1").status_code, 403)
        self.player["is_admin"] = True
        self.assertIn(detail, self.client.get("/admin/llm?uid=17&provider=deepseek").text)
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
        self.assertNotIn(path, raw)
        self.assertEqual(self.client.get("/admin/llm/17/nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()
