"""使用临时数据库和回环 HTTP 服务，不访问真实客户、企微或模型。"""

import base64
import hashlib
import io
import json
import os
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import app
import assistant_ai as ai
import engine
import store
import wecom
from store import config, db, now, scope

ADMIN = {"X-QW-Console": "1"}
UID = "wx-test"
KF = "wk-test"


def incoming(mid, text, who=UID, **kwargs):
    return {
        "msgid": mid,
        "send_time": now(),
        "open_kfid": KF,
        "external_userid": who,
        "origin": 3,
        "msgtype": "text",
        "text": {"content": text},
    } | kwargs


def event(mid, name, **fields):
    return {
        "msgid": mid,
        "send_time": now(),
        "origin": 4,
        "msgtype": "event",
        "event": dict(event_type=name, open_kfid=KF, external_userid=UID, **fields),
    }


class LocalEndpoints(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.reply({"access_token": "local", "expires_in": 7200})

    def do_POST(self):
        path = urlsplit(self.path).path
        value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mock = self.server
        mock.requests.append((path, value))
        if path == "/kf/account/list":
            self.reply({"account_list": [{"open_kfid": KF, "manage_privilege": True, "name": "联调账号"}]})
        elif path == "/kf/add_contact_way":
            self.reply({"url": "https://example.com/kf/test"})
        elif path == "/kf/sync_msg":
            self.reply(mock.pages.pop(0))
        elif path == "/kf/service_state/get":
            self.reply({"service_state": mock.state})
        elif path == "/kf/service_state/trans":
            mock.state = value["service_state"]
            self.reply({"msg_code": "transferred"})
        elif path.startswith("/kf/send_msg"):
            mock.sent.append(value)
            self.reply({"errcode": 0, "msgid": value["msgid"]})
        elif path == "/v1/chat/completions":
            if mock.interrupt:
                mock.interrupt()
            mock.prompts.append(value["messages"])
            status = 200 if self.headers["Authorization"] == "Bearer mock-ai" else 401
            self.reply(
                {
                    "choices": [{"message": {"content": mock.answer}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                },
                status,
            )
        else:
            self.reply({}, 404)

    def reply(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def signed(value, c):
    payload = value.encode()
    packed = os.urandom(16) + struct.pack(">I", len(payload)) + payload + c["corpId"].encode()
    n = 32 - len(packed) % 32
    key = base64.b64decode(c["aesKey"] + "=")
    encrypt = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    encrypted = base64.b64encode(encrypt.update(packed + bytes([n]) * n) + encrypt.finalize()).decode()
    stamp, nonce = str(now()), "random"
    signature = hashlib.sha1("".join(sorted([c["token"], stamp, nonce, encrypted])).encode()).hexdigest()
    return {"timestamp": stamp, "nonce": nonce, "msg_signature": signature}, encrypted


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = ThreadingHTTPServer(("127.0.0.1", 0), LocalEndpoints)
        threading.Thread(target=cls.mock.serve_forever, daemon=True).start()
        cls.root = f"http://127.0.0.1:{cls.mock.server_port}/"
        cls.enterClassContext(patch.object(wecom, "ROOT", cls.root))
        cls.enterClassContext(patch.object(app, "password", ""))

    @classmethod
    def tearDownClass(cls):
        cls.mock.shutdown()
        cls.mock.server_close()

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "DATA", Path(directory)))
        store.init()
        self.mock.state = 0
        self.mock.interrupt = None
        self.mock.answer = "蓝莓盆栽每盆 50 元。"
        self.mock.requests, self.mock.prompts, self.mock.pages, self.mock.sent = [], [], [], []
        self.client = app.app.test_client()
        self.values = {
            "enabled": True,
            "secret": "sample-secret",
            "apiKey": "mock-ai",
            "model": "test-chat",
            "baseUrl": self.root + "v1",
            "corpId": "ww-test",
            "kfId": KF,
            "companyName": "蓝莓庄园",
            "aesKey": base64.b64encode(os.urandom(32)).decode()[:-1],
            "token": "testToken",
            "callback": "https://example.com/wecom/callback",
            "merge": 0,
            "delay": 0,
            "inputPrice": 5,
            "outputPrice": 10,
        }
        self.post("config", {"values": self.values, "rev": 0})
        self.key = scope(config())

    def post(self, endpoint, body):
        response = self.client.post("/api/" + endpoint, headers=ADMIN, json=body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def get(self, endpoint):
        return self.client.get("/api/" + endpoint, headers=ADMIN).get_json()

    def receive(self, records):
        body = "<xml><Event>kf_msg_or_event</Event><OpenKfId>wk-test</OpenKfId><Token>sync</Token></xml>"
        args, encrypted = signed(body, config())
        self.mock.pages.append({"msg_list": records, "next_cursor": "end", "has_more": 0})
        res = self.client.post(
            "/wecom/callback",
            query_string=args,
            data=f"<xml><Encrypt><![CDATA[{encrypted}]]></Encrypt></xml>",
        )
        self.assertEqual(res.data, b"success")
        self.assertTrue(engine.synchronize())

    def process(self, uid=UID):
        engine.process(self.key, uid)

    def test_config_permissions_and_qr(self):
        self.assertEqual(self.client.get("/api/config").status_code, 403)
        self.assertEqual(self.client.get("/", headers={"Host": "bad.invalid"}).status_code, 403)
        self.assertEqual(self.client.post("/api/config", headers=ADMIN, json={"rev": 0}).status_code, 400)
        cfg = self.get("config")
        self.assertTrue(all(cfg["saved"].values()))
        self.assertNotIn("sample-secret", json.dumps(cfg))
        self.assertNotIn(b"sample-secret", (store.DATA / "app.db").read_bytes())
        self.assertEqual(self.post("accounts", cfg)["accounts"][0]["open_kfid"], KF)
        self.assertTrue(self.post("link", cfg)["image"].startswith("data:image/png;base64,iVBOR"))
        self.assertTrue(self.post("model", cfg)["ok"])
        cfg["values"].update(enabled=False, baseUrl="https://test.invalid")
        self.assertFalse(self.post("config", cfg)["saved"]["apiKey"])

    def test_encrypted_callbacks_sync_cursor_restart_and_failure_event(self):
        args, echo = signed("verification-ok", config())
        url = "/wecom/callback"
        result = self.client.get(url, query_string={**args, "echostr": echo})
        self.assertEqual(result.data, b"verification-ok")
        args["nonce"] = "bad"
        self.assertEqual(self.client.get(url, query_string={**args, "echostr": echo}).status_code, 403)
        self.mock.pages.append({"msg_list": [], "next_cursor": "page2", "has_more": 1})
        record = incoming("one", "你们的蓝莓盆栽多少钱？")
        self.receive([record, record])
        store.init()
        self.assertTrue(engine.synchronize())
        self.assertEqual(self.mock.requests[-1][1]["cursor"], "page2")
        self.process()
        self.receive([record])
        self.process()
        self.assertEqual(len(self.mock.sent), 1)
        item = self.mock.sent[0]
        self.assertEqual(item["text"]["content"], self.mock.answer)
        self.assertEqual(item["touser"], UID)
        self.receive([event("fail", "msg_send_fail", fail_msgid=item["msgid"], fail_type=10)])
        status = self.get("status")
        self.assertTrue(status["verified"] and status["last"])
        self.assertEqual(self.get("stats")["counts"]["failures"], 1)
        self.assertEqual(self.get("stats")["counts"]["replies"], 0)

    def test_welcome_and_transfer(self):
        self.receive([event("entry", "enter_session", welcome_code="welcome")])
        self.process()
        self.assertEqual(self.mock.sent[0]["code"], "welcome")
        self.receive([incoming("q", "请求转人工")])
        self.process()
        self.assertEqual(self.mock.state, 2)
        self.assertEqual(self.mock.sent[-1]["code"], "transferred")
        self.receive([incoming("after", "你好")])
        self.process()
        self.assertEqual(len(self.mock.sent), 2)
        self.assertFalse(self.mock.prompts)
        self.assertEqual(self.get("stats")["counts"]["transfers"], 1)

    def test_rules_merge_memory_and_usage(self):
        self.post("config", {"rev": 1, "values": {"merge": 2, "delay": 3}})
        self.post("knowledge", {"category": "产品资料", "title": "蓝莓规格", "body": "蓝莓盆栽每盆五十元。"})
        self.receive([incoming("a", "你好"), incoming("b", "请问蓝莓盆栽价格")])
        self.process()
        self.assertFalse(self.mock.sent)
        with db() as conn:
            conn.execute("UPDATE messages SET due=0")
        self.process()
        self.assertEqual(len(self.mock.sent), 1)
        self.assertIn("五十元", self.mock.prompts[0][0]["content"])
        self.assertIn("你好\n请问", self.mock.prompts[0][-1]["content"])
        self.post("config", {"rev": 2, "values": {"merge": 0, "delay": 0}})
        self.receive([incoming("c", "运费呢")])
        self.process()
        self.assertEqual(self.mock.prompts[-1][-2]["content"], self.mock.answer)
        self.receive([incoming("d", "另一个人", who="other")])
        self.process("other")
        self.assertEqual(len(self.mock.prompts[-1]), 2)
        self.receive([incoming("e", "内部成本？")])
        self.process()
        self.assertEqual(self.mock.sent[-1]["text"]["content"], config()["fallback"])
        self.assertEqual(self.get("stats")["usage"][0]["calls"], 3)
        self.assertAlmostEqual(self.get("stats")["usage"][0]["cost"], 0.003)

    def test_transfer_during_generation_and_manual_pause(self):
        self.receive([incoming("1", "你好")])
        self.mock.interrupt = lambda: setattr(self.mock, "state", 3)
        self.process()
        self.assertFalse(self.mock.sent)
        self.mock.state = 0
        self.mock.interrupt = None
        body = {"scope": self.key, "uid": UID}
        self.post("customer", dict(body, action="pause"))
        self.receive([incoming("2", "你好")])
        self.process()
        self.assertFalse(self.mock.sent)
        self.post("customer", dict(body, action="resume"))
        self.post("customer", dict(body, action="note", note="采购"))
        self.assertEqual(self.get("customers?q=采购")["items"][0]["uid"], UID)
        self.post("customer", dict(body, action="transfer"))
        self.assertEqual(self.mock.state, 2)

    def test_expiry_recall_and_switch(self):
        self.receive(
            [
                incoming("1", "旧消息", send_time=now() - 172801),
                incoming("2", "已撤回"),
                event("3", "user_recall_msg", recall_msgid="2"),
            ]
        )
        self.process()
        self.assertFalse(self.mock.sent)
        self.receive([incoming("4", "已停用")])
        self.post("config", {"rev": 1, "values": {"enabled": False}})
        self.process()
        self.assertFalse(self.mock.sent)
        self.assertEqual(self.get("status")["pending"], 0)

    def test_office_hours_and_limits(self):
        c = dict(config(), schedule="weekdays", start="22:00", end="02:00")
        saturday = datetime(2026, 12, 12, 1, 30, tzinfo=ai.ZONE).timestamp()
        self.assertTrue(ai.open_hours(c, saturday))
        self.assertFalse(ai.open_hours(c, saturday + 86400))
        self.assertLessEqual(len(ai.limit_text(dict(c, maxChars=2000), "好" * 1800).encode()), 2048)
        self.receive([incoming("first", "新咨询")])
        with db() as conn:
            for i in range(5):
                conn.execute(
                    """INSERT INTO messages(scope,uid,mid,role,status,ts)
                            VALUES(?,?,?,'ai','accepted',?)""",
                    (self.key, UID, "sent" + str(i), now()),
                )
        self.process()
        self.assertFalse(self.mock.sent)

    def test_document_ingestion(self):
        from docx import Document
        from openpyxl import Workbook
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        book = Workbook()
        book.active.append(["产品", "价格", 50])
        doc = Document()
        doc.add_paragraph("产品")
        pdf = PdfWriter()
        page = pdf.add_blank_page(200, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 120 Td (Product) Tj ET")
        page[NameObject("/Contents")] = stream
        for suffix, write, word in [
            ("xlsx", book.save, "产品"),
            ("docx", doc.save, "产品"),
            ("pdf", pdf.write, "Product"),
        ]:
            buf = io.BytesIO()
            write(buf)
            buf.seek(0)
            response = self.client.post("/api/extract", headers=ADMIN, data={"file": (buf, "spec." + suffix)})
            self.assertIn(word, response.get_json()["text"])

    def test_concurrent_delivery_and_busy_status(self):
        from concurrent.futures import ThreadPoolExecutor

        self.post("config", {"rev": 1, "values": {"workers": 2}})
        self.receive([incoming(str(i), "咨询", str(i)) for i in range(3)])
        blocked = threading.Event()
        both = threading.Barrier(3, timeout=4)

        def hold(*args):
            both.wait()
            blocked.wait(4)

        with patch.object(wecom, "send", side_effect=hold), ThreadPoolExecutor(max_workers=8) as pool:
            try:
                engine.schedule(pool)
                engine.schedule(pool)
                both.wait()
                stats = self.get("status")
                self.assertEqual((stats["active"], stats["workers"], stats["waiting"]), (2, 2, 1))
            finally:
                blocked.set()
        self.process("2")
        self.assertEqual(self.get("status")["pending"], 0)
        self.assertEqual(self.get("stats")["counts"]["replies"], 3)

    def test_arrivals_do_not_starve_existing_customers(self):
        self.receive([incoming("a", "第一次询价")])

        def other_callback():
            with db() as conn:
                conn.execute(
                    "INSERT INTO inbox(id,scope,token,created,due) VALUES('other',?,?,?,?)",
                    (self.key, store.seal("pending"), now(), now() + 45),
                )

        self.mock.interrupt = other_callback
        self.process()
        self.assertEqual(len(self.mock.sent), 1)
        self.assertEqual(len(self.mock.prompts), 1)

    def test_same_customer_inflight_history(self):
        self.receive([incoming("a", "第一次询价"), incoming("b", "追问")])
        self.process()
        self.process()
        messages = self.mock.prompts[1]
        self.assertEqual([m["content"] for m in messages[1:]], ["第一次询价", self.mock.answer, "追问"])
        self.assertEqual(self.get("stats")["counts"]["replies"], 2)

    def test_paused_during_generation(self):
        self.receive([incoming("a", "咨询")])
        self.mock.interrupt = lambda: self.post(
            "customer", {"scope": self.key, "uid": UID, "action": "pause"}
        )
        self.process()
        self.receive([incoming("b", "暂停后的新问题")])
        self.post("customer", {"scope": self.key, "uid": UID, "action": "resume"})
        self.process()
        self.assertFalse(self.mock.sent)
        self.assertEqual(self.get("status")["pending"], 0)

    def test_capacity_change_inflight_and_validation(self):
        self.assertEqual(config()["workers"], 10)
        for value in (0, 33, 1.5, False, "nan", "500"):
            self.assertEqual(
                self.client.post(
                    "/api/config", headers=ADMIN, json={"rev": 1, "values": {"workers": value}}
                ).status_code,
                400,
            )
        self.receive([incoming("a", "咨询")])
        self.mock.interrupt = lambda: self.post("config", {"rev": 1, "values": {"workers": 32}})
        self.process()
        self.assertEqual(self.get("status")["workers"], 32)
        self.assertEqual(len(self.mock.sent), 1)
        self.assertEqual(len(self.mock.prompts), 1)

    def test_known_rate_limit_cached_retry_and_restart(self):
        self.receive([incoming("a", "咨询")])
        started = time.time()
        with patch.object(wecom, "send", side_effect=store.Retryable("限流", 60)):
            self.process()
        info = self.get("status")
        self.assertEqual((info["waiting"], info["retrying"]), (1, 1))
        store.init()
        with db() as conn:
            due = conn.execute("SELECT due FROM messages WHERE status='pending'").fetchone()[0]
            self.assertGreaterEqual(due, started + 60)
            conn.execute("UPDATE messages SET due=0")
        self.process()
        self.assertEqual(len(self.mock.sent), 1)
        self.assertEqual(len(self.mock.prompts), 1)
        self.assertEqual(self.get("stats")["counts"]["replies"], 1)
        with db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM drafts").fetchone()[0], 0)

    def test_uncertain_delivery_never_replayed(self):
        self.receive([incoming("a", "咨询")])
        with patch.object(wecom, "send", side_effect=store.Problem("超时")) as send:
            self.process()
            store.init()
            self.process()
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.get("stats")["counts"]["failures"], 1)
        self.assertEqual(self.get("status")["pending"], 0)

    def test_malformed_record_does_not_block_other_customers(self):
        self.receive(
            [
                incoming("bad", "异常", who=["invalid"]),
                incoming({"invalid": True}, "异常"),
                incoming("ok", "正常咨询"),
            ]
        )
        self.process()
        self.assertEqual(len(self.mock.sent), 1)
        self.assertFalse(self.get("status")["syncError"])
        self.assertIn("格式异常", self.get("status")["problem"])

    def test_changed_knowledge_cancels_outdated_answer(self):
        self.receive([incoming("a", "蓝莓价格多少")])
        self.mock.interrupt = lambda: self.post(
            "knowledge", {"category": "产品资料", "title": "蓝莓价格", "body": "现在每盆六十元"}
        )
        self.process()
        self.assertFalse(self.mock.sent)
        self.mock.interrupt = None
        self.mock.answer = "每盆六十元"
        self.process()
        self.assertIn("六十元", self.mock.prompts[-1][0]["content"])
        self.assertEqual([m["text"]["content"] for m in self.mock.sent], ["每盆六十元"])

    def test_ai_rate_limit_shared_then_fallback(self):
        self.receive([incoming("a", "报价"), incoming("b", "地址", who="other")])
        with patch.dict(ai._limited_until, {}, clear=True), patch.object(ai.requests, "post") as post:
            post.return_value.status_code = 429
            post.return_value.headers = {"Retry-After": "20"}
            self.process()
            self.process("other")
            self.assertEqual(self.get("status")["retrying"], 2)
            self.assertFalse(self.mock.sent)
            for _ in range(2):
                with db() as conn:
                    conn.execute("UPDATE messages SET due=0")
                self.process()
            self.assertEqual(post.call_count, 1)
            self.assertEqual(self.mock.sent[0]["text"]["content"], config()["fallback"])

    def test_duplicate_receipt_and_stale_cursor(self):
        value = "<xml><Event>kf_msg_or_event</Event><OpenKfId>wk-test</OpenKfId><Token>sync</Token></xml>"
        params, encrypted = signed(value, config())
        body = f"<xml><Encrypt>{encrypted}</Encrypt></xml>"
        for i in range(2):
            response = self.client.post("/wecom/callback", query_string=params, data=body)
            self.assertEqual(response.data, b"success")
            if i == 0:
                self.mock.pages.append({"next_cursor": "new", "msg_list": [incoming("a", "咨询")]})
                self.assertTrue(engine.synchronize())
        self.assertFalse(engine.synchronize())
        self.assertEqual(self.get("status")["pending"], 1)

    def test_throttle_shared_only_by_same_api(self):
        with (
            patch.dict(wecom._cooldown, {}, clear=True),
            patch.object(wecom, "_call", side_effect=store.Retryable("限流", 60)) as api,
        ):
            for _ in range(3):
                with self.assertRaises(store.Retryable):
                    wecom.api(config(), "send_msg", {})
            self.assertEqual(api.call_count, 1)
            with self.assertRaises(store.Retryable):
                wecom.api(config(), "sync_msg", {})
            self.assertEqual(api.call_count, 2)

    def test_customer_page_continuation(self):
        self.receive([incoming(str(i), "咨询", f"wx{i:02d}") for i in range(55)])
        batch = self.get("customers")
        self.assertEqual(len(batch["items"]), 50)
        self.assertTrue(batch["more"])
        tail = batch["items"][-1]
        self.receive([incoming("new", "新客户", "first", send_time=now() + 1)])
        next_page = self.get(f"customers?last={tail['last']}&after={tail['uid']}")
        self.assertEqual(len(next_page["items"]), 5)
        self.assertFalse(next_page["more"])
        self.assertTrue({i["uid"] for i in batch["items"]}.isdisjoint(i["uid"] for i in next_page["items"]))
