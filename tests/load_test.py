"""使用真实调度器、临时 SQLite 和本机 HTTP 替身测量同一时刻到达的咨询。"""

import argparse
import json
import math
import threading
import time
from collections import Counter
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

from test_flow import LocalEndpoints, Workflow, incoming, signed

import engine
from store import config, db, now


class LoadServer(ThreadingHTTPServer):
    request_queue_size = 256

    def __init__(self, options):
        super().__init__(("127.0.0.1", 0), DelayHandler)
        self.options = options
        self.lock = threading.Lock()
        self.live = Counter()
        self.peaks = Counter()
        self.completed = []
        self.started = 0
        self.calls = Counter()
        self.arrivals = []
        self.unread = 0
        self.state = 0


class DelayHandler(LocalEndpoints):
    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/kf/account/list":
            return super().do_POST()
        value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s = self.server
        with s.lock:
            s.live[path] += 1
            s.peaks[path] = max(s.peaks[path], s.live[path])
            s.calls[path] += 1
        try:
            time.sleep(s.options.model if path == "/v1/chat/completions" else s.options.wx)
            if path == "/kf/sync_msg":
                with s.lock:
                    batch = s.arrivals[s.unread : s.unread + 500]
                    s.unread += len(batch)
                    response = {
                        "next_cursor": str(s.unread),
                        "has_more": int(s.unread < len(s.arrivals)),
                        "msg_list": batch,
                    }
            elif path == "/kf/service_state/get":
                response = {"service_state": 0}
            elif path == "/kf/send_msg":
                with s.lock:
                    s.completed.append(
                        (value["touser"], value["text"]["content"], time.monotonic() - s.started)
                    )
                response = {"msgid": value["msgid"], "errcode": 0}
            elif path == "/v1/chat/completions":
                text = value["messages"][-1]["content"]
                response = {"choices": [{"message": {"content": text}}]}
            else:
                raise AssertionError(path)
        finally:
            with s.lock:
                s.live[path] -= 1
        self.reply(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--workers", type=int)
    parser.add_argument("--model", type=float, default=0.35)
    parser.add_argument("--wx", type=float, default=0.05)
    parser.add_argument("--interval", type=float, default=0)
    parser.add_argument("--delay", type=int, default=0)
    parser.add_argument("--merge", type=int, default=0)
    args = parser.parse_args()
    if args.count < 1 or min(args.interval, args.model, args.wx) < 0:
        parser.error("需要至少 1 个客户，时间不得为负")
    import app
    import wecom

    with LoadServer(args) as mock:
        threading.Thread(target=mock.serve_forever, daemon=True).start()
        case = Workflow()
        case.root = f"http://127.0.0.1:{mock.server_port}/"
        app.password = ""
        wecom.ROOT = case.root
        case.mock = mock
        case.setUp()
        fields = {"delay": args.delay, "merge": args.merge}
        if args.workers:
            fields["workers"] = args.workers
        case.post("config", {"rev": 1, "values": fields})
        c = config()
        threading.Thread(target=engine.run, daemon=True).start()
        start = mock.started = time.monotonic()
        sent_at = {}
        batch_size = 1 if args.interval else args.count
        for first in range(0, args.count, batch_size):
            with mock.lock:
                for i in range(first, first + batch_size):
                    uid = f"client-{i:04}"
                    sent_at[uid] = time.monotonic() - start
                    message = incoming("m" + uid, uid, uid, send_time=now())
                    mock.arrivals.append(message)
                    if i % 10 == 0:
                        mock.arrivals.append(message)
            params, encrypted = signed(
                "<xml><Event>kf_msg_or_event</Event><OpenKfId>wk-test</OpenKfId><Token>sync</Token></xml>", c
            )
            resp = case.client.post(
                "/wecom/callback", query_string=params, data=f"<xml><Encrypt>{encrypted}</Encrypt></xml>"
            )
            assert resp.data == b"success"
            if args.interval:
                time.sleep(args.interval)
        duration_in = time.monotonic() - start
        deadline = time.monotonic() + max(60, args.count * 0.5)
        while time.monotonic() < deadline:
            if len(mock.completed) >= args.count:
                with db() as conn:
                    todo = conn.execute(
                        "SELECT count(*) FROM messages WHERE status IN ('pending','sending')"
                    ).fetchone()[0]
                if not todo:
                    break
            time.sleep(0.02)
        results = list(mock.completed)
        total = max((r[2] for r in results), default=0)
        clients = {uid for uid, _, _ in results}
        waits = sorted(t - sent_at[uid] for uid, _, t in results)

        def quantile(p):
            return round(waits[math.ceil(p * len(waits)) - 1], 3) if waits else None

        report = {
            "customers": args.count,
            "configurable": c.get("workers", 5),
            "emitted_s": round(duration_in, 3),
            "total_s": round(total, 3),
            "p50_s": quantile(0.5),
            "p95_s": quantile(0.95),
            "max_s": quantile(1),
            "replies_per_s": round(len(results) / total, 2) if total else 0,
            "missing": len(set(sent_at) - clients),
            "duplicates": len(results) - len(clients),
            "wrong": sum(uid != body for uid, body, _ in results),
            "peaks": dict(mock.peaks),
            "calls": dict(mock.calls),
        }
        print(json.dumps(report, ensure_ascii=False), flush=True)
        assert not (report["missing"] or report["duplicates"] or report["wrong"])
        mock.shutdown()


if __name__ == "__main__":
    main()
