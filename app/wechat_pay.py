"""WeChat Pay API v3 Native payments for the web channel."""

import base64
import json
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from flask import current_app, url_for

from .identities import NoRedirect

SETTINGS = ("APP_ID", "MERCHANT_ID", "CERT_SERIAL", "PRIVATE_KEY_FILE", "PUBLIC_KEY_ID", "PUBLIC_KEY_FILE", "API_V3_KEY")


def setting(name):
    return current_app.config.get(f"WECHAT_PAY_{name}", "")


def enabled():
    return bool(current_app.config["PUBLIC_ORIGIN"] and all(setting(name) for name in SETTINGS))


def _verify(headers, data):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        if headers.get("Wechatpay-Serial") != setting("PUBLIC_KEY_ID"):
            raise ValueError("Payment public key mismatch")
        timestamp = headers["Wechatpay-Timestamp"]
        if abs(time.time() - int(timestamp)) > 300:
            raise ValueError("Payment message expired")
        signed = timestamp.encode() + b"\n" + headers["Wechatpay-Nonce"].encode() + b"\n" + data + b"\n"
        signature = base64.b64decode(headers["Wechatpay-Signature"], validate=True)
        key = serialization.load_pem_public_key(Path(setting("PUBLIC_KEY_FILE")).read_bytes())
        key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except (KeyError, InvalidSignature, OSError, TypeError, ValueError) as error:
        raise ValueError("Payment signature rejected") from error


def _request(method, path, fields=None):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode() if fields is not None else b""
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    message = f"{method}\n{path}\n{timestamp}\n{nonce}\n".encode() + body + b"\n"
    key = serialization.load_pem_private_key(Path(setting("PRIVATE_KEY_FILE")).read_bytes(), password=None)
    signature = base64.b64encode(key.sign(message, padding.PKCS1v15(), hashes.SHA256())).decode()
    auth = (f'WECHATPAY2-SHA256-RSA2048 mchid="{setting("MERCHANT_ID")}",nonce_str="{nonce}",'
            f'timestamp="{timestamp}",serial_no="{setting("CERT_SERIAL")}",signature="{signature}"')
    request = Request("https://api.mch.weixin.qq.com" + path, data=body if fields is not None else None, method=method,
                      headers={"Authorization": auth, "Accept": "application/json", "Content-Type": "application/json",
                               "Wechatpay-Serial": setting("PUBLIC_KEY_ID"), "User-Agent": "Questly/WeChatPay"})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        raw = response.read(262145)
        if response.status == 204 and not raw:
            return {}
        _verify(response.headers, raw)
    return json.loads(raw) if raw else {}


def _notify_url():
    return current_app.config["PUBLIC_ORIGIN"] + url_for("billing.notify")


def create_order(order):
    response = _request("POST", "/v3/pay/transactions/native", {
        "appid": setting("APP_ID"), "mchid": setting("MERCHANT_ID"), "description": "Questly 家庭会员",
        "out_trade_no": order["_id"], "notify_url": _notify_url(),
        "time_expire": order["expires_at"].isoformat(timespec="seconds"),
        "amount": {"total": order["amount"], "currency": order["currency"]},
    })
    code = response.get("code_url")
    if not isinstance(code, str) or not code.startswith("weixin://wxpay/") or len(code) > 1024:
        raise ValueError("Invalid payment QR code")
    return code


def query_order(order):
    path = "/v3/pay/transactions/out-trade-no/" + order["_id"] + "?" + urlencode({"mchid": setting("MERCHANT_ID")})
    return _request("GET", path)


def close_order(order):
    _request("POST", "/v3/pay/transactions/out-trade-no/" + order["_id"] + "/close",
             {"mchid": setting("MERCHANT_ID")})


def request_refund(order, refund):
    return _request("POST", "/v3/refund/domestic/refunds", {
        "out_trade_no": order["_id"], "out_refund_no": refund["_id"], "notify_url": _notify_url(),
        "amount": {"refund": order["amount"], "total": order["amount"], "currency": order["currency"]},
    })


def query_refund(refund):
    return _request("GET", "/v3/refund/domestic/refunds/" + refund["_id"])


def notify(headers, data):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _verify(headers, data)
    try:
        event = json.loads(data)
        resource = event["resource"]
        if resource["algorithm"] != "AEAD_AES_256_GCM":
            raise ValueError("Unknown WeChat Pay cipher")
        body = AESGCM(setting("API_V3_KEY").encode()).decrypt(resource["nonce"].encode(),
            base64.b64decode(resource["ciphertext"], validate=True), resource.get("associated_data", "").encode())
        return event["id"], event["event_type"], json.loads(body)
    except (KeyError, TypeError, InvalidTag, ValueError) as error:
        raise ValueError("Invalid payment notification") from error
