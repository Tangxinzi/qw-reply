"""持久化游标与待回复消息。单进程同步器，多客户并行，同一客户串行发送。"""

import json
import logging
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

import assistant_ai as ai
import wecom
from store import (
    CONFIG_LOCK,
    MAX_WORKERS,
    Problem,
    Retryable,
    config,
    db,
    digest,
    meta,
    now,
    put,
    scope,
    seal,
    unseal,
)

wake = threading.Event()
dispatch = threading.Event()
_registry = threading.Lock()
customer_locks = weakref.WeakValueDictionary()
_active = set()


def active_clients(key):
    with _registry:
        return {uid for account, uid in _active if account == key}


def user_lock(uid):
    # 独立锁只保护一个客户的最终提交与人工操作。没有使用者的锁自动回收。
    with _registry:
        lock = customer_locks.get(uid)
        if lock is None:
            lock = customer_locks[uid] = threading.RLock()
        return lock


def mark(conn, ids, status, detail=""):
    conn.executemany(
        "UPDATE messages SET status=?,detail=?,code=NULL WHERE id=?", [(status, detail, item) for item in ids]
    )


def state_update(conn, key, uid, state):
    conn.execute("UPDATE customers SET state=? WHERE scope=? AND uid=?", (state, key, uid))
    if state in (2, 3, 4):
        conn.execute(
            """UPDATE messages SET status='skipped',code=NULL
                        WHERE scope=? AND uid=? AND status='pending'""",
            (key, uid),
        )


def ingest(conn, c, record):
    """和 cursor 更新共用事务。首轮拉到的历史只入库，不补发。"""
    key = scope(c)
    event = record.get("event") or {}
    item = event or record
    if item.get("open_kfid") != c["kfId"]:
        return
    uid = item.get("external_userid")
    mid = record.get("msgid")
    if not uid:
        return
    if not isinstance(uid, str) or not isinstance(mid, str) or not mid:
        raise ValueError("消息或客户标识异常")
    ts = int(record.get("send_time") or 0)
    role, status, code, due = "event", "received", None, 0
    body = event.get("event_type", "")
    if not isinstance(body, str) or any(
        event.get(name) is not None and not isinstance(event[name], str)
        for name in ("fail_msgid", "recall_msgid", "welcome_code")
    ):
        raise ValueError("事件格式异常")
    current = c["enabled"] and ts >= c["since"] and now() - ts < 48 * 3600
    if record.get("origin") in (3, 5):
        role = "customer" if record["origin"] == 3 else "human"
        body = (record.get("text") or {}).get("content", "").strip()
        if not body:
            body = "[" + record.get("msgtype", "未知") + "]"
            if role == "customer":
                role = "media"
        if current and role in ("customer", "media"):
            status = "pending"
            due = time.time() + max(c["delay"], c["merge"])
    elif (
        body == "enter_session"
        and current
        and event.get("welcome_code")
        and c["welcome"]
        and 0 <= now() - ts < 20
        and ai.open_hours(c)
    ):
        role, code, status = "welcome", seal(event["welcome_code"]), "pending"
    inserted = conn.execute(
        """INSERT OR IGNORE INTO messages
        (scope,uid,mid,role,body,ts,status,due,code) VALUES(?,?,?,?,?,?,?,?,?)""",
        (key, uid, mid, role, body, ts, status, due, code),
    )
    if not inserted.rowcount:
        return
    conn.execute(
        """INSERT INTO customers(scope,uid,last) VALUES(?,?,?)
                 ON CONFLICT(scope,uid) DO UPDATE SET last=max(last,excluded.last)""",
        (key, uid, ts),
    )
    if role in ("customer", "media"):
        put(conn, "last:" + key, max(ts, meta(conn, "last:" + key, 0)))
        conn.execute("UPDATE customers SET state=0 WHERE scope=? AND uid=? AND state=4", (key, uid))
        if (
            status == "pending"
            and conn.execute("SELECT paused FROM customers WHERE scope=? AND uid=?", (key, uid)).fetchone()[0]
        ):
            mark(conn, [inserted.lastrowid], "skipped", "客户已暂停 AI")
            return
        if status == "pending" and c["merge"]:
            conn.execute(
                """UPDATE messages SET due=max(due,?) WHERE scope=? AND uid=?
                         AND status='pending' AND role IN ('customer','media') AND ts>=?""",
                (due, key, uid, ts - c["merge"]),
            )
    elif role == "human":
        state_update(conn, key, uid, 3)
    elif body == "session_status_change":
        end = event.get("change_type") == 3
        state_update(conn, key, uid, 4 if end else 3)
    elif body == "msg_send_fail":
        detail = f"微信报告发送失败，类型 {event.get('fail_type')}"
        conn.execute(
            "UPDATE messages SET status='failed',detail=? WHERE scope=? AND mid=?",
            (detail, key, event.get("fail_msgid")),
        )
        put(conn, "problem:" + key, detail)
    elif body in ("user_recall_msg", "servicer_recall_msg"):
        conn.execute(
            """UPDATE messages SET status='recalled',body='[消息已撤回]'
                     WHERE scope=? AND uid=? AND mid=?""",
            (key, uid, event.get("recall_msgid")),
        )


def synchronize():
    c = config()
    key = scope(c)
    with db() as conn:
        ticket = conn.execute(
            "SELECT * FROM inbox WHERE scope=? AND due<=? ORDER BY created DESC LIMIT 1", (key, time.time())
        ).fetchone()
        if not ticket:
            return False
        tickets = conn.execute("SELECT id FROM inbox WHERE scope=?", (key,)).fetchall()
        cursor = meta(conn, "cursor:" + key)
    params = {"open_kfid": c["kfId"], "limit": 500}
    if cursor:
        params["cursor"] = cursor
    if now() - ticket["created"] < 570 and unseal(ticket["token"]):
        params["token"] = unseal(ticket["token"])
    try:
        result = wecom.api(c, "sync_msg", params)
        if not isinstance(result.get("msg_list", []), list) or result.get("has_more", 0) not in (0, 1):
            raise Problem("微信返回的消息列表异常")
        next_cursor = result.get("next_cursor")
        if (
            not next_cursor
            and not result.get("msg_list")
            and not result.get("has_more")
            and "msg_list" in result
        ):
            next_cursor = cursor
        elif not isinstance(next_cursor, str) or not next_cursor:
            raise Problem("微信同步未返回有效游标")
        if result.get("has_more") and next_cursor == cursor:
            raise Problem("微信同步游标没有前进")
        with CONFIG_LOCK:
            c = config()
            if scope(c) != key:
                return True
            with db() as conn:
                for record in result.get("msg_list", []):
                    if not isinstance(record, dict) or not record.get("msgid"):
                        put(conn, "problem:" + key, "已跳过缺少消息 ID 的微信记录")
                        continue
                    try:
                        ingest(conn, c, record)
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        put(conn, "problem:" + key, "已跳过格式异常的微信记录，请核对平台事件")
                if next_cursor:
                    put(conn, "cursor:" + key, next_cursor)
                put(conn, "sync:" + key, now())
                put(conn, "syncError:" + key, "")
                if not result.get("has_more"):
                    conn.executemany("DELETE FROM inbox WHERE id=?", tickets)
    except Exception as exc:  # noqa: BLE001 - 同步失败保留整页游标和未处理回调
        with db() as conn:
            backoff = min(300, 2 ** min(ticket["tries"] + 1, 9))
            if isinstance(exc, Retryable):
                backoff = max(backoff, exc.seconds)
            due = time.time() + backoff
            conn.executemany(
                "UPDATE inbox SET due=?,tries=tries+1 WHERE id=?",
                [(due, r["id"]) for r in tickets],
            )
            put(
                conn,
                "syncError:" + key,
                str(exc) if isinstance(exc, Problem) else "微信消息同步失败，将自动重试",
            )
        return False
    return True


def reserve(conn, key, uid, mid, text, role, ids):
    # 发送前先登记唯一的下行 ID，网络超时时必须核实结果，避免重复打扰客户。
    row = conn.execute(
        """INSERT OR IGNORE INTO messages(scope,uid,mid,role,body,ts,status,reply_to)
                        VALUES(?,?,?,?,?,?,'sending',?)""",
        (key, uid, mid, role, text, now(), ids[-1] if ids else None),
    )
    mark(conn, ids, "done")
    return bool(row.rowcount)


def deliver(c, uid, mid, text, role, ids, code=None):
    key = scope(c)
    with db() as conn:
        # 在同一事务内检查和预留，保证暂停、撤回或切换账号后不会开始新的发送。
        if meta(conn, "replyRevision") != c["generation"]:
            return
        if ids and not still_pending(conn, key, uid, ids):
            return
        if not text:
            mark(conn, ids, "skipped")
            return
        if not code:
            latest = conn.execute(
                """SELECT max(id) FROM messages WHERE scope=? AND uid=?
                                   AND role IN ('customer','media')""",
                (key, uid),
            ).fetchone()[0]
            sent = conn.execute(
                """SELECT count(*) FROM messages WHERE scope=? AND uid=? AND id>?
                                 AND role IN ('ai','rule','away','fallback') AND status!='failed'""",
                (key, uid, latest),
            ).fetchone()[0]
            if sent >= 5:
                mark(conn, ids, "skipped", "已达到本轮 5 条限制")
                return
        if not reserve(conn, key, uid, mid, text, role, ids):
            return
    try:
        wecom.send(c, uid, text, mid, code)
        status, detail = "accepted", ""
    except Retryable as exc:
        # 只有明确被拒绝的请求可以重试。超时等不明确结果保留原记录。
        if ids:
            with db() as conn:
                removed = conn.execute(
                    """DELETE FROM messages WHERE scope=? AND mid=? AND status='sending'
                       AND (SELECT CAST(value AS INTEGER) FROM meta WHERE name='replyRevision')=?""",
                    (key, mid, c["generation"]),
                )
                if not removed.rowcount:
                    conn.execute(
                        """UPDATE messages SET status='failed',detail=? WHERE scope=?
                                 AND mid=? AND status='sending'""",
                        (str(exc), key, mid),
                    )
                else:
                    conn.executemany(
                        "UPDATE messages SET status='pending',code=? WHERE id=? AND status='done'",
                        [(seal(code) if code else None, i) for i in ids],
                    )
            raise
        status, detail = "failed", str(exc)
    except Problem as exc:
        detail = str(exc)
        status = "failed" if isinstance(exc, wecom.ApiRefusal) else "unknown"
    with db() as conn:
        conn.execute(
            """UPDATE messages SET status=?,detail=?
                     WHERE scope=? AND mid=? AND status='sending'""",
            (status, detail, key, mid),
        )
        if detail:
            put(conn, "problem:" + key, detail)


def to_human(c, uid, ids, text):
    state, code = wecom.transfer(c, uid)
    key = scope(c)
    with db() as conn:
        mark(conn, ids, "done")
        state_update(conn, key, uid, state)
        mid = digest(f"{key}:{uid}:{code}:{time.time_ns()}")[:32]
        conn.execute(
            """INSERT INTO messages(scope,uid,mid,role,body,ts,status)
                     VALUES(?,?,?,'transfer',?,?,'done')""",
            (key, uid, mid, "已转人工接待" if state == 3 else "已转入人工接待池", now()),
        )
    if code and text:
        deliver(c, uid, digest(key + code)[:32], text, "notice", [], code)
    return state


def history(conn, key, uid, first, rounds):
    if not rounds:
        return []
    rows = conn.execute(
        """SELECT role,body FROM messages WHERE scope=? AND uid=? AND coalesce(reply_to,id)<?
                        AND role IN ('customer','ai','rule','away','fallback','human')
                        AND status IN ('received','done','accepted') AND ts>?
                        ORDER BY coalesce(reply_to,id) DESC,id DESC LIMIT ?""",
        (key, uid, first, now() - 172800, rounds * 2),
    )
    return [
        {"role": "user" if r["role"] == "customer" else "assistant", "content": r["body"][:2000]}
        for r in reversed(rows.fetchall())
    ]


def pending(conn, key, uid, merge):
    rows = conn.execute(
        """SELECT * FROM messages WHERE scope=? AND uid=? AND status='pending'
                        ORDER BY (role='welcome') DESC,id LIMIT 30""",
        (key, uid),
    ).fetchall()
    if not rows or rows[0]["due"] > time.time():
        return []
    group = [rows[0]]
    if merge and rows[0]["role"] != "welcome":
        length = len(group[0]["body"])
        for row in rows[1:]:
            if row["ts"] - group[-1]["ts"] > merge:
                break
            length += 1 + len(row["body"])
            if length > 8000:
                break
            if row["due"] > time.time():
                conn.execute("UPDATE messages SET due=? WHERE id=?", (row["due"], group[0]["id"]))
                return []
            group.append(row)
    return group


def still_pending(conn, key, uid, ids):
    rows = conn.execute(
        """SELECT id FROM messages WHERE scope=? AND uid=? AND status='pending'
                    ORDER BY (role='welcome') DESC,id LIMIT ?""",
        (key, uid, len(ids)),
    )
    return ids == [row[0] for row in rows]


def defer(c, uid, group, signature, result, error):
    key = scope(c)
    ids = [row["id"] for row in group]
    first = group[0]
    message = str(error) if isinstance(error, Problem) else "处理异常，请检查会话"
    with db() as conn:
        if meta(conn, "replyRevision") != c["generation"] or not still_pending(conn, key, uid, ids):
            return
        put(conn, "problem:" + key, message)
        if first["tries"] >= 3 or isinstance(error, wecom.ApiRefusal):
            mark(conn, ids, "failed", message)
            return
        wait = max(2 ** (first["tries"] + 1), getattr(error, "seconds", 0))
        # 最终状态查询失败或明确限流时复用已生成的内容，避免重复向模型付费。
        if result and first["role"] != "welcome":
            conn.execute("INSERT OR REPLACE INTO drafts VALUES(?,?,?,?)", (first["id"], signature, *result))
        due = time.time() + wait
        conn.executemany(
            """UPDATE messages SET tries=tries+1,due=?,detail=?
                           WHERE id=? AND status='pending'""",
            [(due, message, i) for i in ids],
        )


def generate(c, group, context):
    if any(row["role"] == "media" for row in group):
        return "transfer", ai.limit_text(c, c["handoff"])
    text = "\n".join(row["body"] for row in group)
    try:
        role, answer, _ = ai.answer(c, text, context, "live")
        return role, answer
    except Problem as exc:
        if isinstance(exc, Retryable) and group[0]["tries"] < 2:
            raise
        with db() as conn:
            put(conn, "problem:" + scope(c), str(exc))
        return "fallback", ai.limit_text(c, c["fallback"])


def process(key, uid):
    c = config()
    if not c["enabled"] or key != scope(c):
        return
    with db() as conn:
        group = pending(conn, key, uid, c["merge"])
        if not group:
            return
        ids = [row["id"] for row in group]
        first, last = group[0], group[-1]
        welcome = first["role"] == "welcome"
        customer = conn.execute("SELECT * FROM customers WHERE scope=? AND uid=?", (key, uid)).fetchone()
        ttl = 20 if welcome else 172800
        if customer["paused"] or now() - last["ts"] >= ttl:
            mark(conn, ids, "skipped", "客户已暂停 AI" if customer["paused"] else "已超时")
            return
        context = history(conn, key, uid, first["id"], c["rounds"])
        signature = digest(json.dumps([c["generation"], ids, context], ensure_ascii=False))
        cached = conn.execute(
            "SELECT role,body FROM drafts WHERE first_id=? AND signature=?", (first["id"], signature)
        ).fetchone()
    mid = digest(key + first["mid"] + "\0" + last["mid"])[:32]
    result = None
    try:
        if welcome:
            result = "greeting", ai.limit_text(c, c["welcome"])
        elif cached:
            result = tuple(cached)
        else:
            state = wecom.state(c, uid)
            with db() as conn:
                if meta(conn, "replyRevision") != c["generation"]:
                    return
                if not still_pending(conn, key, uid, ids):
                    return
                state_update(conn, key, uid, state)
            if state not in (0, 1):
                return
            result = generate(c, group, context)
        role, text = result
        # 微信状态查询不占用数据库或配置锁。发送前只复核这个客户的原始消息。
        final_state = None if welcome else wecom.state(c, uid)
        with user_lock(uid):
            with CONFIG_LOCK, db() as conn:
                if meta(conn, "replyRevision") != c["generation"]:
                    return
                if not still_pending(conn, key, uid, ids):
                    return
                row = conn.execute(
                    "SELECT paused,state FROM customers WHERE scope=? AND uid=?", (key, uid)
                ).fetchone()
                if row["paused"] or now() - last["ts"] >= ttl or (welcome and row["state"] in (2, 3)):
                    mark(conn, ids, "skipped")
                    return
                if final_state is not None and final_state not in (0, 1):
                    state_update(conn, key, uid, final_state)
                    return
            if role == "transfer":
                to_human(c, uid, ids, text)
            else:
                code = unseal(first["code"]) if welcome else None
                deliver(c, uid, mid, text, role, ids, code)
    except Exception as exc:  # noqa: BLE001 - 隔离单个会话并限制重试次数
        defer(c, uid, group, signature, result, exc)


def sync_loop(stop):
    while not stop.is_set():
        wake.clear()
        try:
            if synchronize():
                dispatch.set()
                continue
        except Exception as exc:  # noqa: BLE001 - 保留任务，异常不影响其他客户接待
            logging.getLogger(__name__).error("回调同步异常 %s", type(exc).__name__)
        wake.wait(1)


def finish(pair, future):
    with _registry:
        _active.discard(pair)
    if future.exception():
        logging.getLogger(__name__).error("接待任务异常 %s", type(future.exception()).__name__)
    dispatch.set()


def schedule(pool):
    c = config()
    if not c["enabled"]:
        return
    key = scope(c)
    with _registry:
        free = c["workers"] - len(_active)
    if free <= 0:
        return
    # 每个客户只看队首消息。前一条正在退避重试时，后面的新问题不能插队。
    with db() as conn:
        pairs = conn.execute(
            """WITH heads AS (
                SELECT uid, due, id, row_number() OVER (
                    PARTITION BY uid ORDER BY (role='welcome') DESC, id
                ) AS position FROM messages WHERE scope=? AND status='pending'
            ) SELECT uid FROM heads WHERE position=1 AND due<=? ORDER BY due,id LIMIT ?""",
            (key, time.time(), c["workers"]),
        ).fetchall()
    for row in pairs:
        pair = (key, row["uid"])
        with _registry:
            if pair in _active:
                continue
            _active.add(pair)
        try:
            future = pool.submit(process, *pair)
        except RuntimeError:
            with _registry:
                _active.discard(pair)
            raise
        future.add_done_callback(lambda f, current=pair: finish(current, f))
        free -= 1
        if not free:
            break


def run(stop=None):
    stop = stop or threading.Event()
    sync = threading.Thread(target=sync_loop, args=(stop,), name="wecom-sync", daemon=True)
    sync.start()
    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="client") as pool:
            while not stop.is_set():
                dispatch.clear()
                try:
                    schedule(pool)
                except Exception as exc:  # noqa: BLE001 - 服务持续调度，仅记录错误类型
                    logging.getLogger(__name__).error("调度异常 %s", type(exc).__name__)
                dispatch.wait(0.25)
    finally:
        stop.set()
        wake.set()
        sync.join(timeout=15)
