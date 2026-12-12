"""企业微信加密回调和微信客服 API。所有请求都由服务端发出。"""

import base64
import binascii
import hashlib
import hmac
import struct
import threading
import time
from xml.etree.ElementTree import ParseError

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from store import Problem, Retryable, callback_id, db, digest, now, put, scope, seal

ROOT = "https://qyapi.weixin.qq.com/cgi-bin/"
_token = {}
_token_lock = threading.Lock()
_rate_lock = threading.Lock()
_cooldown = {}


class ApiRefusal(Problem):
    """微信明确返回的业务错误，和未知送达结果分开处理。"""


class Rejected(Exception):
    pass


def decrypt(c, params, encrypted):
    token, key = c["token"], c["aesKey"]
    timestamp = params.get("timestamp", "")
    nonce = params.get("nonce", "")
    if not (token and key and encrypted and c["corpId"] and timestamp.isdigit() and nonce):
        raise Rejected()
    if len(timestamp) > 12 or abs(now() - int(timestamp)) > 600:
        raise Rejected()
    expected = hashlib.sha1("".join(sorted([token, timestamp, nonce, encrypted])).encode()).hexdigest()
    if not hmac.compare_digest(expected.encode(), params.get("msg_signature", "").encode()):
        raise Rejected()
    aes = base64.b64decode(key + "=", validate=True)
    decoder = Cipher(algorithms.AES(aes), modes.CBC(aes[:16])).decryptor()
    raw = decoder.update(base64.b64decode(encrypted, validate=True)) + decoder.finalize()
    if not raw or len(raw) % 32:
        raise Rejected()
    pad = raw[-1]
    if pad < 1 or pad > 32 or raw[-pad:] != bytes([pad]) * pad:
        raise Rejected()
    raw = raw[:-pad]
    if len(raw) < 20:
        raise Rejected()
    end = 20 + struct.unpack(">I", raw[16:20])[0]
    if raw[end:] != c["corpId"].encode():
        raise Rejected()
    return raw[20:end]


def callback(c, params, body=None):
    try:
        if body is None:
            echo = decrypt(c, params, params.get("echostr", ""))
            with db() as conn:
                put(conn, "verified:" + callback_id(c), now())
            return echo
        encrypted = ElementTree.fromstring(body).findtext("Encrypt")
        payload = ElementTree.fromstring(decrypt(c, params, encrypted))
    except (ParseError, DefusedXmlException, ValueError, binascii.Error, TypeError, LookupError):
        raise Rejected()
    if payload.findtext("Event") != "kf_msg_or_event":
        return b"success"
    if not c["kfId"] or payload.findtext("OpenKfId") != c["kfId"]:
        return b"success"
    # 先持久化，再向微信应答。拉取、生成和发送都在后台运行。
    timestamp = now()
    with db() as conn:
        receipt = digest(encrypted)
        conn.execute("DELETE FROM receipts WHERE expiry<?", (timestamp,))
        accepted = conn.execute(
            "INSERT OR IGNORE INTO receipts VALUES(?,?)", (receipt, int(params["timestamp"]) + 600)
        )
        if not accepted.rowcount:
            return b"success"
        put(conn, "verified:" + callback_id(c), timestamp)
        put(conn, "callback:" + scope(c), timestamp)
        conn.execute(
            """INSERT OR IGNORE INTO inbox(id,scope,token,created,due)
                        VALUES(?,?,?,?,?)""",
            (receipt, scope(c), seal(payload.findtext("Token") or ""), timestamp, timestamp),
        )
    return b"success"


def request_json(method, endpoint, **options):
    try:
        res = requests.request(method, ROOT + endpoint, timeout=(4, 9), allow_redirects=False, **options)
        if res.status_code == 429:
            retry = res.headers.get("Retry-After", "")
            raise Retryable("企业微信限流，稍后再试", min(int(retry), 3600) if retry.isdigit() else 60)
        if res.status_code != 200:
            raise Problem(f"企业微信 HTTP {res.status_code}，请检查网络和应用权限")
        data = res.json()
        if not isinstance(data, dict):
            raise Problem("企业微信响应格式异常")
        return data
    except (requests.RequestException, ValueError):
        raise Problem("企业微信接口连接失败，请检查网络和服务器可信 IP") from None


def check(data):
    code = data.get("errcode", 0)
    if code == 45009:
        raise Retryable("企业微信 45009 · 超出接口频率，等待重试", 60)
    if code == -1:
        raise Retryable("企业微信繁忙，等待重试", 2)
    if code:
        reason = {
            40013: "企业 ID 无效",
            40001: "应用 Secret 或访问凭据无效",
            40014: "访问凭据无效",
            42001: "访问凭据已过期",
            60020: "请配置应用可信 IP",
            48002: "请检查自建应用的接口权限",
            60030: "请检查应用可见范围",
        }.get(code, "请核对微信客服权限、账号和当前会话状态")
        raise ApiRefusal(f"企业微信 {code} · {reason}")
    return data


def access(c, expired=None):
    if not c["corpId"] or not c["secret"]:
        raise Problem("请填写企业 ID 和自建应用 Secret")
    key = digest(c["corpId"] + "\0" + c["secret"])
    with _token_lock:
        if _token.get("key") == key and _token["expiry"] > now() and _token["value"] != expired:
            return _token["value"]
        result = check(
            request_json("GET", "gettoken", params={"corpid": c["corpId"], "corpsecret": c["secret"]})
        )
        if not result.get("access_token"):
            raise Problem("企业微信未返回访问凭据")
        _token.update(
            key=key, value=result["access_token"], expiry=now() + int(result.get("expires_in", 7200)) - 120
        )
        return _token["value"]


def api(c, method, body):
    # 同一企业的同一接口收到限流后，共享等待时间，避免其他客户持续撞限。
    key = (c["corpId"], method)
    with _rate_lock:
        remaining = _cooldown.get(key, 0) - time.monotonic()
        if remaining > 0:
            raise Retryable("企业微信接口正在限流", int(remaining) + 1)
    try:
        return _call(c, method, body)
    except Retryable as exc:
        if exc.seconds:
            with _rate_lock:
                _cooldown[key] = max(_cooldown.get(key, 0), time.monotonic() + exc.seconds)
        raise


def _call(c, method, body):
    token = access(c)
    result = request_json("POST", "kf/" + method, params={"access_token": token}, json=body)
    if result.get("errcode") in (40014, 42001, 40001):
        result = request_json("POST", "kf/" + method, params={"access_token": access(c, token)}, json=body)
    return check(result)


def accounts(c):
    result = []
    while True:
        batch = api(c, "account/list", {"offset": len(result), "limit": 100}).get("account_list", [])
        result.extend({k: row.get(k) for k in ("open_kfid", "name", "manage_privilege")} for row in batch)
        if len(batch) < 100:
            return result


def verify_account(c):
    account = next((a for a in accounts(c) if a["open_kfid"] == c["kfId"]), None)
    if account is None:
        raise Problem("未找到指定的客服账号，请重新获取账号列表")
    if account["manage_privilege"] is False:
        raise Problem("请在微信客服后台为此账号启用「通过 API 管理」")


def state(c, uid):
    data = api(c, "service_state/get", {"open_kfid": c["kfId"], "external_userid": uid})
    if data.get("service_state") not in range(5):
        raise Problem("未能确认微信客服会话状态")
    return data["service_state"]


def transfer(c, uid):
    target = 3 if c["agent"] else 2
    data = {"open_kfid": c["kfId"], "external_userid": uid, "service_state": target}
    if c["agent"]:
        data["servicer_userid"] = c["agent"]
    return target, api(c, "service_state/trans", data).get("msg_code", "")


def send(c, uid, text, mid, code=None):
    payload = {"msgid": mid, "msgtype": "text", "text": {"content": text}}
    if code:
        result = api(c, "send_msg_on_event", dict(payload, code=code))
    else:
        result = api(c, "send_msg", dict(payload, touser=uid, open_kfid=c["kfId"]))
    if not result.get("msgid"):
        raise Problem("消息接口没有返回消息 ID，请核实送达情况")
    return result
