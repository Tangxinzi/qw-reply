"""短事务管理配置、同步游标、对话、知识和任务。运行一个服务实例。"""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

DATA = Path(os.getenv("QW_DATA", Path(__file__).parent / "data"))
LOCK = threading.RLock()
MAX_WORKERS = 32
_connection = None
CONFIG_LOCK = threading.RLock()
KEYS = ("secret", "token", "aesKey", "apiKey")
DEFAULT = dict.fromkeys(
    [
        *KEYS,
        "corpId",
        "kfId",
        "callback",
        "companyName",
        "industry",
        "business",
        "contact",
        "hours",
        "address",
        "agent",
    ],
    "",
)
DEFAULT.update(
    provider="openai",
    baseUrl="https://api.openai.com/v1",
    model="gpt-4o-mini",
    prompt="你是公司的在线客服小智。根据公司资料，用简洁、亲切的中文回答。信息不足时先询问具体需求，不编造价格、库存或服务承诺，必要时请客户回复「转人工」。",
    welcome="您好！我是智能客服小智 👋\n请问有什么可以帮您？",
    fallback="这个问题需要进一步确认，您可以补充一下具体需求，或回复「转人工」联系同事。",
    keywords="人工，投诉，找客服",
    handoff="好的，已为您转交人工客服，请稍候。",
    banned="内部成本，内部折扣",
    workers=10,
    delay=3,
    merge=2,
    maxChars=300,
    rounds=6,
    schedule="all",
    start="09:00",
    end="18:00",
    away="现在是非服务时间，您的留言已收到，我们会在上班后处理。",
    inputPrice=0.0,
    outputPrice=0.0,
    enabled=False,
)


class Problem(Exception):
    """可以安全显示给管理员的错误。"""


class Retryable(Problem):
    """平台明确拒收或尚未提交，允许延后重试。"""

    def __init__(self, message, seconds=0):
        super().__init__(message)
        self.seconds = seconds


def now():
    return int(time.time())


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def scope(c):
    return digest(c["corpId"] + "\0" + c["kfId"])


def callback_id(c):
    return digest("\0".join(c[k] for k in ("corpId", "token", "aesKey", "callback")))


@contextlib.contextmanager
def db():
    # 同一进程内串行短事务，复用连接，避免每次访问都重新打开和回收 WAL。
    with LOCK, _connection:
        yield _connection


def init():
    global cipher, _connection
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = DATA / "master.key"
    if not key.exists():
        if (DATA / "app.db").exists():
            raise RuntimeError("请恢复与 app.db 同一备份的 master.key。")
        with key.open("xb") as f:
            os.chmod(key, 0o600)
            f.write(Fernet.generate_key())
    cipher = Fernet(key.read_bytes())
    with LOCK:
        if _connection is not None:
            _connection.close()
        _connection = sqlite3.connect(DATA / "app.db", timeout=10, check_same_thread=False)
        _connection.row_factory = sqlite3.Row
    with db() as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, body BLOB, rev INTEGER, since INTEGER);
            CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, expiry INTEGER);
            CREATE INDEX IF NOT EXISTS ix_receipt_expiry ON receipts(expiry);
            CREATE TABLE IF NOT EXISTS inbox(
                id TEXT PRIMARY KEY, scope TEXT, token BLOB, created INTEGER, due INTEGER, tries INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS customers(
                scope TEXT, uid TEXT, note TEXT DEFAULT '', paused INTEGER DEFAULT 0,
                state INTEGER DEFAULT 0, last INTEGER DEFAULT 0, PRIMARY KEY(scope,uid));
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY, scope TEXT, uid TEXT, mid TEXT, role TEXT, body TEXT,
                ts INTEGER, status TEXT, due INTEGER DEFAULT 0, code BLOB, tries INTEGER DEFAULT 0,
                detail TEXT DEFAULT '', UNIQUE(scope,mid));
            CREATE INDEX IF NOT EXISTS ix_history ON messages(scope,uid,id);
            CREATE INDEX IF NOT EXISTS ix_pending ON messages(scope,status,due);
            CREATE INDEX IF NOT EXISTS ix_ready ON messages(scope,uid,id) WHERE status='pending';
            CREATE INDEX IF NOT EXISTS ix_customers ON customers(scope,last DESC,uid);
            CREATE INDEX IF NOT EXISTS ix_inbox ON inbox(scope,due);
            CREATE TABLE IF NOT EXISTS drafts(
                first_id INTEGER PRIMARY KEY, signature TEXT, role TEXT, body TEXT);
            CREATE TRIGGER IF NOT EXISTS drop_draft AFTER UPDATE OF status ON messages
                WHEN OLD.status='pending' AND NEW.status!='pending'
                BEGIN DELETE FROM drafts WHERE first_id=OLD.id; END;
            CREATE TABLE IF NOT EXISTS knowledge(
                id INTEGER PRIMARY KEY, title TEXT, category TEXT, body TEXT, updated INTEGER);
            CREATE TABLE IF NOT EXISTS usage(
                id INTEGER PRIMARY KEY, scope TEXT, ts INTEGER, kind TEXT, model TEXT,
                ok INTEGER, incoming INTEGER, outgoing INTEGER, cost REAL);
        """)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        if "reply_to" not in columns:
            conn.execute("ALTER TABLE messages ADD COLUMN reply_to INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_usage ON usage(scope,ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_stats ON messages(scope,ts)")
        conn.execute(
            "UPDATE messages SET status='unknown',detail='服务重启，需核对送达情况' WHERE status='sending'"
        )
        conn.execute("INSERT OR IGNORE INTO settings VALUES(1,?,0,0)", (seal(DEFAULT),))
        # 从旧版升级时，用当时的配置版本作为回复版本起点。
        conn.execute("INSERT OR IGNORE INTO meta SELECT 'replyRevision',rev FROM settings WHERE id=1")
    config()


def seal(value):
    return cipher.encrypt(json.dumps(value, ensure_ascii=False).encode())


def unseal(value):
    return json.loads(cipher.decrypt(value))


def meta(conn, name, default=None):
    row = conn.execute("SELECT value FROM meta WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def put(conn, name, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (name, json.dumps(value)))


def invalidate_replies(conn):
    put(conn, "replyRevision", meta(conn, "replyRevision") + 1)
    conn.execute("DELETE FROM drafts")


def config():
    with db() as conn:
        data, rev, since = conn.execute("SELECT body,rev,since FROM settings").fetchone()
        generation = meta(conn, "replyRevision")
    return {**DEFAULT, **unseal(data), "rev": rev, "since": since, "generation": generation}


def public(c):
    visible = {k: c[k] for k in DEFAULT if k not in KEYS}
    return {"values": visible, "saved": {k: bool(c[k]) for k in KEYS}, "rev": c["rev"]}


def validate_url(value, callback=False):
    if not value:
        return
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise Problem("地址或端口格式有误")
    local = url.hostname in ("127.0.0.1", "localhost", "::1")
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or port == 0
        or "\\" in value
        or re.search(r"\s", value)
        or not (url.scheme == "https" or (local and url.scheme == "http"))
    ):
        raise Problem("请使用不含账号、查询参数的 HTTPS 地址。本机可使用 HTTP")
    if callback and url.path != "/wecom/callback":
        raise Problem("回调地址请使用 https://你的域名/wecom/callback")


def draft(data):
    saved = config()
    if data.get("rev") != saved["rev"]:
        raise Problem("配置已在其他窗口更新，请刷新后再试")
    fields = data.get("values")
    if not isinstance(fields, dict):
        raise Problem("缺少配置内容")
    c = saved.copy()
    for name, default in DEFAULT.items():
        if name not in fields:
            continue
        value = fields[name]
        if name in KEYS and value == "":
            continue
        if isinstance(default, str):
            if not isinstance(value, str) or len(value) > 10000:
                raise Problem("请检查配置内容长度")
            c[name] = value.strip()
        elif type(default) is bool:
            c[name] = value is True
        else:
            if isinstance(value, bool) or (
                type(default) is int and isinstance(value, float) and not value.is_integer()
            ):
                raise Problem("请检查参数，接待人数、秒数和字数必须是整数")
            try:
                c[name] = type(default)(value)
            except (TypeError, ValueError, OverflowError):
                raise Problem("请输入有效数字")
    c["baseUrl"] = c["baseUrl"].rstrip("/")
    # 更换服务地址或企业时，禁止把之前保存的密钥发往新目标。
    if c["baseUrl"] != saved["baseUrl"] and not fields.get("apiKey"):
        c["apiKey"] = ""
    if c["corpId"] != saved["corpId"]:
        for key in ("token", "secret", "aesKey"):
            if not fields.get(key):
                c[key] = ""
    clear = data.get("clear", [])
    if not isinstance(clear, list):
        raise Problem("请检查密钥设置")
    for key in KEYS:
        if key in clear:
            c[key] = ""
    validate_url(c["baseUrl"])
    validate_url(c["callback"], True)
    if c["token"] and not re.fullmatch("[a-zA-Z0-9]{3,32}", c["token"]):
        raise Problem("Token 需要 3 至 32 位英文字母或数字")
    if c["aesKey"] and not re.fullmatch("[a-zA-Z0-9+/]{43}", c["aesKey"]):
        raise Problem("EncodingAESKey 需要 43 位有效字符")
    limits = {
        "workers": (1, MAX_WORKERS),
        "delay": (0, 60),
        "merge": (0, 30),
        "rounds": (0, 20),
        "maxChars": (10, 2000),
        "inputPrice": (0, 1000000),
        "outputPrice": (0, 1000000),
    }
    for name, (low, high) in limits.items():
        if not low <= c[name] <= high:
            label = "并发接待人数" if name == "workers" else name
            raise Problem(f"{label} 数值须在 {low} 至 {high} 之间")
    if c["schedule"] not in ("all", "daily", "weekdays"):
        raise Problem("请选择接待时段")
    for k in ("start", "end"):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", c[k]):
            raise Problem("请填写起止时间")
    if c["schedule"] != "all" and c["start"] == c["end"]:
        raise Problem("全天服务请选择全天接待")
    return c


def save_config(c):
    saved = config()
    if saved["rev"] != c["rev"]:
        raise Problem("配置已更新，请刷新后再试")
    switched = scope(c) != scope(saved)
    since = saved["since"]
    if c["enabled"] and (switched or not saved["enabled"]):
        since = now()
    with db() as conn:
        if switched or not c["enabled"]:
            conn.execute("UPDATE messages SET status='skipped',code=NULL WHERE status='pending'")
        if switched:
            conn.execute("DELETE FROM inbox")
        # 单独调整接待数量时保留已经开始的生成任务。业务或凭证变更才作废旧结果。
        if any(c[k] != saved[k] for k in DEFAULT if k != "workers"):
            invalidate_replies(conn)
        body = seal({key: c[key] for key in DEFAULT})
        conn.execute("UPDATE settings SET rev=rev+1,body=?,since=? WHERE id=1", (body, since))
    return public(config())
