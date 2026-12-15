"""WeChat Pay API v3 Native payments for the web channel."""

import base64
import json
import secrets
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from flask import current_app

from .identities import NoRedirect

SETTINGS = ("APP_ID", "MERCHANT_ID", "CERT_SERIAL", "PRIVATE_KEY_FILE", "PUBLIC_KEY_ID", "PUBLIC_KEY_FILE", "API_V3_KEY")


def setting(name):
    return current_app.config.get(f"WECHAT_PAY_{name}", "")


def enabled():
    return bool(current_app.config["PUBLIC_ORIGIN"] and all(setting(name) for name in SETTINGS))


def check_configuration():
    """Inspect mounted files locally without sending requests or returning credential values."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    if not enabled():
        return "incomplete" if any(setting(name) for name in SETTINGS) else "off"
    if len(setting("API_V3_KEY").encode()) != 32:
        return "invalid"
    try:
        private = serialization.load_pem_private_key(Path(setting("PRIVATE_KEY_FILE")).read_bytes(), password=None)
        public = serialization.load_pem_public_key(Path(setting("PUBLIC_KEY_FILE")).read_bytes())
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        return "invalid"
    if (not isinstance(private, rsa.RSAPrivateKey) or not isinstance(public, rsa.RSAPublicKey)
            or private.key_size != 2048 or public.key_size != 2048
            or private.public_key().public_numbers() == public.public_numbers()):
        return "invalid"
    return "configured"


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
    try:
        response = build_opener(NoRedirect()).open(request, timeout=8)
    except HTTPError as error:
        # Only a signed, channel-specific "not found" can authorize a retry.
        if method == "GET" and error.code == 404:
            with error:
                raw = error.read(262145)
                _verify(error.headers or {}, raw)
                detail = json.loads(raw)
                expected = "RESOURCE_NOT_EXISTS" if path.startswith("/v3/refund/") else "ORDER_NOT_EXIST"
                if not isinstance(detail, dict) or detail.get("code") != expected:
                    raise ValueError("Unconfirmed payment lookup") from error
        raise
    with response:
        raw = response.read(262145)
        if response.status == 204 and not raw:
            return {}
        _verify(response.headers, raw)
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Invalid payment response")
    return result


def _notify_url():
    # Reconciliation runs in a CLI app context without a request or SERVER_NAME.
    origin = current_app.config["PUBLIC_ORIGIN"]
    return origin + current_app.url_map.bind("localhost").build("billing.notify")


def _check_merchant(order):
    if order.get("mchid") != setting("MERCHANT_ID") or order.get("appid") != setting("APP_ID"):
        raise ValueError("Order belongs to a different merchant or application")


def create_order(order):
    _check_merchant(order)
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
    _check_merchant(order)
    path = "/v3/pay/transactions/out-trade-no/" + order["_id"] + "?" + urlencode({"mchid": setting("MERCHANT_ID")})
    return _request("GET", path)


def close_order(order):
    _check_merchant(order)
    _request("POST", "/v3/pay/transactions/out-trade-no/" + order["_id"] + "/close",
             {"mchid": setting("MERCHANT_ID")})


def request_refund(order, refund):
    _check_merchant(order)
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
    except (KeyError, TypeError, AttributeError, InvalidTag, ValueError) as error:
        raise ValueError("Invalid payment notification") from error
