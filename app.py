"""管理工作台、微信回调和应用入口。"""

import base64
import hmac
import io
import os
import threading
from datetime import datetime
from urllib.parse import urlsplit

import qrcode
from flask import Flask, Response, jsonify, request
from waitress import serve
from werkzeug.exceptions import HTTPException

import assistant_ai as ai
import engine
import store
import wecom
from store import (
    CONFIG_LOCK,
    DEFAULT,
    Problem,
    callback_id,
    config,
    db,
    draft,
    meta,
    now,
    public,
    save_config,
    scope,
)

app = Flask(__name__, static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 9 * 1024 * 1024
app.json.ensure_ascii = False
password = os.getenv("QW_ADMIN_PASSWORD", "")


@app.before_request
def private_console():
    if request.path == "/wecom/callback":
        request.max_content_length = 128 * 1024
        return
    if request.host.split(":")[0] not in ("localhost", "127.0.0.1"):
        return "后台仅允许本机访问", 403
    if password:
        auth = request.authorization
        if (
            not auth
            or auth.type != "basic"
            or auth.username != "admin"
            or not hmac.compare_digest((auth.password or "").encode(), password.encode())
        ):
            return Response("请使用管理账号登录", 401, {"WWW-Authenticate": 'Basic realm="QW"'})
    if request.path.startswith("/api/"):
        if request.headers.get("X-QW-Console") != "1":
            return jsonify(error="请从管理页面操作"), 403
        origin = request.headers.get("Origin")
        if origin and origin != request.host_url.rstrip("/"):
            return jsonify(error="来源校验失败"), 403


@app.after_request
def headers(response):
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
        }
    )
    return response


@app.errorhandler(Problem)
def problem(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(HTTPException)
def http_error(error):
    return jsonify(error="文件请控制在 8 MB 以内" if error.code == 413 else "请求格式或地址有误"), error.code


@app.get("/")
def home():
    return app.send_static_file("index.html")


@app.route("/wecom/callback", methods=["GET", "POST"], provide_automatic_options=False)
def receive():
    if request.method not in ("GET", "POST"):
        return "", 405
    try:
        body = request.get_data() if request.method == "POST" else None
        output = wecom.callback(config(), request.args, body)
    except wecom.Rejected:
        return "invalid request", 403
    engine.wake.set()
    return Response(output, content_type="text/plain; charset=utf-8")


def payload():
    data = request.get_json()
    if not isinstance(data, dict):
        raise Problem("请检查提交内容")
    return data


@app.get("/api/config")
def load():
    return public(config())


@app.post("/api/config")
def save():
    c = draft(payload())
    if c["enabled"]:
        if any(
            not c[k]
            for k in (
                "corpId",
                "kfId",
                "callback",
                "secret",
                "token",
                "aesKey",
                "model",
                "baseUrl",
                "apiKey",
                "fallback",
            )
        ):
            raise Problem("开启正式回复前，请补齐企业微信、回调、AI 配置及无法回答时的回复")
        previous = config()
        if not previous["enabled"] or any(c[k] != previous[k] for k in ("corpId", "kfId", "secret")):
            wecom.verify_account(c)
    with CONFIG_LOCK:
        saved = save_config(c)
    engine.dispatch.set()
    return saved


@app.post("/api/reset")
def reset():
    with CONFIG_LOCK:
        return save_config(dict(DEFAULT, rev=payload().get("rev")))


@app.get("/api/status")
def status():
    c = config()
    key = scope(c)
    active = engine.active_clients(key)
    with db() as conn:
        backlog = conn.execute(
            """SELECT uid, count(*) AS pending, min(ts) AS oldest,
                                max(tries) AS retry FROM messages WHERE scope=? AND status='pending'
                                GROUP BY uid""",
            (key,),
        ).fetchall()
        queued = [r for r in backlog if r["uid"] not in active]
        return {
            "version": "3.1",
            "workers": c["workers"],
            "active": len(active),
            "waiting": len(queued),
            "retrying": sum(row["retry"] > 0 for row in queued),
            "oldest": max(0, now() - min(row["oldest"] for row in queued)) if queued else 0,
            "verified": meta(conn, "verified:" + callback_id(c)),
            "callback": meta(conn, "callback:" + key),
            "synced": meta(conn, "sync:" + key),
            "last": meta(conn, "last:" + key),
            "problem": meta(conn, "problem:" + key),
            "syncError": meta(conn, "syncError:" + key),
            "enabled": c["enabled"],
            "rev": c["rev"],
            "pending": sum(r["pending"] for r in backlog),
        }


@app.post("/api/accounts")
def accounts():
    return {"accounts": wecom.accounts(draft(payload()))}


@app.post("/api/link")
def link():
    c = draft(payload())
    if not c["kfId"]:
        raise Problem("请先选择或填写客服账号 ID")
    url = wecom.api(c, "add_contact_way", {"open_kfid": c["kfId"]}).get("url", "")
    if urlsplit(url).scheme != "https":
        raise Problem("微信未返回有效的客服链接")
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return {"url": url, "image": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}


@app.post("/api/model")
def model_test():
    c = draft(payload())
    ai.complete(c, [{"role": "user", "content": "连通性测试，请仅回复 OK"}], "test")
    return {"ok": True}


@app.post("/api/chat")
def trial():
    data = payload()
    c = draft(data)
    question = data.get("question", "")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise Problem("请输入 1 至 2000 字的问题")
    history = []
    if not isinstance(data.get("history", []), list):
        raise Problem("请检查对话记录")
    for entry in data.get("history", [])[-40:]:
        if (
            isinstance(entry, dict)
            and entry.get("role") in ("user", "assistant")
            and isinstance(entry.get("content"), str)
        ):
            history.append({"role": entry["role"], "content": entry["content"][:2000]})
    action, text, sources = ai.answer(c, question, history, "trial")
    if action == "transfer":
        text = "【模拟转人工】" + text
    return {"text": text, "action": action, "sources": sources}


@app.get("/api/knowledge")
def knowledge():
    with db() as conn:
        entries = conn.execute("""SELECT id,title,category,substr(body,1,130) AS summary,
                               length(body) AS size,updated FROM knowledge ORDER BY updated DESC,id DESC""")
        return {"items": [dict(r) for r in entries], "categories": ai.CATEGORIES}


@app.post("/api/extract")
def extract():
    file = request.files.get("file")
    if not file or not file.filename or len(file.read(8388609)) > 8388608:
        raise Problem("请选择一个 8 MB 以内的文件")
    file.seek(0)
    return {"text": ai.extract(file)}


@app.post("/api/knowledge")
def add_knowledge():
    entry = payload()
    title, category, body = (str(entry.get(k, "")).strip() for k in ["title", "category", "body"])
    if not 1 <= len(title) <= 120 or not 1 <= len(body) <= ai.MAX_TEXT or category not in ai.CATEGORIES:
        raise Problem("请选择分类，填写标题和正文（最多 30 万字）")
    with db() as conn:
        values = (title, category, body, now())
        if entry.get("id"):
            updated = conn.execute(
                """UPDATE knowledge SET title=?,category=?,body=?,updated=max(updated+1,?)
                                 WHERE id=? AND updated=?""",
                (*values, entry["id"], entry.get("updated")),
            )
            if not updated.rowcount:
                raise Problem("条目已变更，请刷新后重新编辑")
        else:
            conn.execute("INSERT INTO knowledge(title,category,body,updated) VALUES(?,?,?,?)", values)
        store.invalidate_replies(conn)
    ai.chunk_terms.cache_clear()
    return {"ok": True}


@app.route("/api/knowledge/<int:item>", methods=["GET", "DELETE"])
def entry(item):
    with db() as conn:
        row = conn.execute("SELECT * FROM knowledge WHERE id=?", (item,)).fetchone()
        if not row:
            raise Problem("条目不存在")
        if request.method == "DELETE":
            conn.execute("DELETE FROM knowledge WHERE id=?", (item,))
            store.invalidate_replies(conn)
            ai.chunk_terms.cache_clear()
            return {"ok": True}
        return dict(row)


@app.get("/api/customers")
def customers():
    key = scope(config())
    q = request.args.get("q", "").strip()[:120]
    offset = min(2**60, max(0, request.args.get("offset", 0, type=int)))
    last = min(2**62, request.args.get("last", 2**62, type=int))
    after = request.args.get("after", "")
    with db() as conn:
        rows = conn.execute(
            """SELECT c.*, (SELECT substr(body,1,100) FROM messages m
                     WHERE m.scope=c.scope AND m.uid=c.uid AND role NOT IN ('event','welcome')
                     ORDER BY id DESC LIMIT 1) AS summary
                     FROM customers c WHERE scope=? AND (instr(uid,?) OR instr(note,?))
                     AND (last<? OR (last=? AND uid>?))
                     ORDER BY last DESC,uid LIMIT 51 OFFSET ?""",
            (key, q, q, last, last, after, offset),
        ).fetchall()
        return {"items": [dict(row) for row in rows[:50]], "more": len(rows) > 50}


@app.get("/api/conversation")
def conversation():
    key = scope(config())
    uid = request.args.get("uid", "")
    if request.args.get("scope", key) != key:
        raise Problem("客服账号已变更，请刷新")
    before = min(2**62, max(0, request.args.get("before", 2**62, type=int)))
    with db() as conn:
        rows = conn.execute(
            """SELECT id,role,body,ts,status,detail FROM messages WHERE scope=?
                           AND uid=? AND role NOT IN ('event','welcome') AND id<? ORDER BY id DESC LIMIT 101""",
            (key, uid, before),
        ).fetchall()
        return {"items": [dict(r) for r in reversed(rows[:100])], "more": len(rows) > 100}


@app.post("/api/customer")
def customer():
    data = payload()
    uid, action = data.get("uid"), data.get("action")
    if not isinstance(uid, str) or not uid:
        raise Problem("请先选择客户")
    with engine.user_lock(uid):
        c = config()
        key = scope(c)
        with db() as conn:
            row = conn.execute("SELECT * FROM customers WHERE scope=? AND uid=?", (key, uid)).fetchone()
            if not row or key != data.get("scope"):
                raise Problem("请重新选择客户")
            if action == "note":
                conn.execute(
                    "UPDATE customers SET note=? WHERE scope=? AND uid=?",
                    (str(data.get("note", ""))[:100], key, uid),
                )
            elif action in ("pause", "resume"):
                conn.execute(
                    "UPDATE customers SET paused=? WHERE scope=? AND uid=?",
                    (int(action == "pause"), key, uid),
                )
                if action == "pause":
                    conn.execute(
                        """UPDATE messages SET status='skipped',code=NULL
                                  WHERE scope=? AND uid=? AND status='pending'""",
                        (key, uid),
                    )
            elif action not in ("transfer", "refresh"):
                raise Problem("无效操作")
        if action in ("transfer", "refresh"):
            state = wecom.state(c, uid)
            with CONFIG_LOCK, db() as conn:
                if conn.execute("SELECT rev FROM settings").fetchone()[0] != c["rev"]:
                    raise Problem("配置发生变化，请刷新后重试")
                engine.state_update(conn, key, uid, state)
            if action == "transfer":
                if state not in (0, 1):
                    raise Problem("当前会话已结束、排队或处于人工接待中")
                engine.to_human(c, uid, [], ai.limit_text(c, c["handoff"]))
        with db() as conn:
            latest = conn.execute("SELECT * FROM customers WHERE scope=? AND uid=?", (key, uid)).fetchone()
        return {"ok": True, "customer": dict(latest)}


@app.get("/api/stats")
def stats():
    key = scope(config())
    days = request.args.get("days", 7, type=int)
    if days not in (1, 7, 30, 0):
        raise Problem("无效统计范围")
    today = datetime.now(ai.ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    since = int(today.timestamp()) - (days - 1) * 86400 if days else 0
    with db() as conn:
        counts = conn.execute(
            """SELECT count(DISTINCT CASE WHEN role IN ('customer','media') THEN uid END) people,
            count(*) FILTER(WHERE role IN ('customer','media')) inbound,
            count(*) FILTER(WHERE status='accepted') replies,
            count(*) FILTER(WHERE role='transfer') transfers,
            count(*) FILTER(WHERE status IN ('failed','unknown')) failures
            FROM messages WHERE scope=? AND ts>=?""",
            (key, since),
        ).fetchone()
        usage = conn.execute(
            """SELECT kind,model,count(*) calls,sum(ok) successes,sum(incoming) incoming,
            sum(outgoing) outgoing,sum(cost) cost FROM usage WHERE scope=? AND ts>=?
            GROUP BY kind,model ORDER BY count(*) DESC""",
            (key, since),
        ).fetchall()
        return {"counts": dict(counts), "usage": [dict(r) for r in usage]}


if __name__ == "__main__":
    import fcntl

    bind = os.getenv("QW_BIND", "127.0.0.1")
    port = int(os.getenv("QW_PORT", "8765"))
    if bind != "127.0.0.1" and not password:
        raise SystemExit("非本机监听必须设置 QW_ADMIN_PASSWORD")
    os.umask(0o077)
    store.DATA.mkdir(parents=True, exist_ok=True)
    lock = (store.DATA / "service.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("该数据目录已有服务正在运行")
    store.init()
    threading.Thread(target=engine.run, name="dispatcher", daemon=True).start()
    print(f"企微智答  http://127.0.0.1:{port}", flush=True)
    serve(app, host=bind, port=port, threads=10, max_request_body_size=10 * 1024 * 1024)
