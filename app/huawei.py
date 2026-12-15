"""Exchange a short-lived authorization code over the provider's HTTPS APIs."""

import json
import re
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import current_app
from jwt import PyJWKClient, PyJWTError, decode

AUTHORIZE = "https://oauth-login.cloud.huawei.com/oauth2/v3/authorize"
TOKEN = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"
TOKEN_INFO = "https://oauth-api.cloud.huawei.com/rest.php?nsp_fmt=JSON&nsp_svc=huawei.oauth2.user.getTokenInfo"
MOBILE_INFO = "https://account.cloud.huawei.com/rest.php?nsp_svc=GOpen.User.getInfo"
QUICK_LOGIN = "https://account-api.cloud.huawei.com/oauth2/v6/quickLogin/getPhoneNumber"
ISSUER = "https://accounts.huawei.com"
SIGNING_KEYS = PyJWKClient("https://oauth-login.cloud.huawei.com/oauth2/v3/certs", timeout=4)


@dataclass(frozen=True)
class HuaweiIdentity:
    union_id: str
    phone: str = ""
    email: str = ""
    phone_verified: bool = False
    email_verified: bool = False


class QuickLoginError(ValueError):
    def __init__(self, code):
        self.code = code if type(code) is int else None
        super().__init__("Huawei quick login failed")


class AuthorizationCodeError(ValueError):
    """The user can obtain a fresh authorization code from Huawei."""


def enabled(channel):
    return bool(current_app.config["PUBLIC_ORIGIN"] and all(
        current_app.config[f"HUAWEI_{channel}_{key}"] for key in ("ID", "SECRET")
    ))


def redirect_uri():
    return current_app.config["PUBLIC_ORIGIN"] + "/auth/huawei/callback"


def authorize_url(state, *, include_email=True):
    return AUTHORIZE + "?" + urlencode({
        "client_id": current_app.config["HUAWEI_WEB_ID"], "redirect_uri": redirect_uri(),
        "response_type": "code", "scope": "openid email" if include_email else "openid", "state": state,
    })


def _post(url, fields, *, as_json=False):
    body = json.dumps(fields) if as_json else urlencode(fields)
    content_type = "application/json" if as_json else "application/x-www-form-urlencoded"
    request = Request(url, data=body.encode(), headers={"Content-Type": content_type})
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read(65536))


def _new_code_needed(response):
    return isinstance(response, dict) and (response.get("error") == "invalid_grant"
            or str(response.get("sub_error")) in ("20155", "20156", "20158"))


def _phone(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("00"):
        value = "+" + value[2:]
    return value if re.fullmatch(r"\+?[1-9][0-9]{7,14}", value) else ""


def _email_claims(id_token, client_id, union_id):
    signing_key = SIGNING_KEYS.get_signing_key_from_jwt(id_token)
    claims = decode(id_token, signing_key.key, algorithms=["RS256", "PS256"], audience=client_id, issuer=ISSUER,
                    options={"require": ["iss", "aud", "sub", "exp", "iat"]})
    if claims["sub"] != union_id or claims.get("azp", client_id) != client_id:
        raise ValueError("Huawei ID token does not match the verified account")
    value = claims.get("email")
    if not isinstance(value, str) or len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        return "", False
    return value.lower(), claims.get("email_verified") is True


def verified_quick_identity(code):
    if not isinstance(code, str) or not 1 <= len(code) <= 4096 or not enabled("APP"):
        raise ValueError("Invalid quick login request")
    info = _post(QUICK_LOGIN, {
        "code": code,
        "clientId": current_app.config["HUAWEI_APP_ID"],
        "clientSecret": current_app.config["HUAWEI_APP_SECRET"],
    }, as_json=True)
    if not isinstance(info, dict):
        raise ValueError("Invalid Huawei quick login response")
    status = info.get("resultCode", 0)
    if isinstance(status, str) and re.fullmatch(r"[0-9]{1,10}", status):
        status = int(status)
    if type(status) is not int or status != 0:
        raise QuickLoginError(status)
    union_id = info.get("unionId")
    if any(not isinstance(value, str) or not value.strip() for value in (union_id, info.get("openId"))):
        raise ValueError("Huawei identity could not be verified")
    phone = _phone(info.get("phoneNumber"))
    return HuaweiIdentity(union_id, phone=phone, phone_verified=bool(phone and info.get("phoneNumberValid") == 1))


def verified_identity(code, channel, *, include_contacts=True):
    if not enabled(channel):
        raise ValueError("Invalid login request")
    if not isinstance(code, str) or not 1 <= len(code) <= 4096:
        raise AuthorizationCodeError("Missing or invalid Huawei authorization code")
    client_id = current_app.config[f"HUAWEI_{channel}_ID"]
    fields = {
        "grant_type": "authorization_code", "code": code, "client_id": client_id,
        "client_secret": current_app.config[f"HUAWEI_{channel}_SECRET"],
    }
    if channel == "WEB":
        fields["redirect_uri"] = redirect_uri()
    try:
        credentials = _post(TOKEN, fields)
    except HTTPError as error:
        if error.code != 400:
            raise
        with error:
            failure = json.loads(error.read(65536))
        if not _new_code_needed(failure):
            raise
        raise AuthorizationCodeError("Huawei authorization code was rejected") from error
    if _new_code_needed(credentials):
        raise AuthorizationCodeError("Huawei authorization code expired or was already used")
    if not isinstance(credentials, dict) or not credentials.get("access_token"):
        raise ValueError("Missing access token")
    info = _post(TOKEN_INFO, {"access_token": credentials["access_token"], "open_id": "OPENID"})
    if not isinstance(info, dict):
        raise ValueError("Invalid Huawei identity response")
    union_id = info.get("union_id")
    if (info.get("client_id") != client_id or not info.get("open_id")
            or not isinstance(union_id, str) or not union_id or info.get("type", 0) != 0):
        raise ValueError("Huawei identity could not be verified")
    if not include_contacts:
        return HuaweiIdentity(union_id)
    scope = credentials.get("scope")
    scopes = scope.split() if isinstance(scope, str) else []
    id_token = credentials.get("id_token")
    email, email_verified = "", False
    if "email" in scopes and isinstance(id_token, str):
        try:
            email, email_verified = _email_claims(id_token, client_id, union_id)
        except (PyJWTError, ValueError, OSError) as error:
            current_app.logger.warning("Huawei email could not be read (%s)", type(error).__name__)
    phone = ""
    if "phone" in scopes:
        try:
            details = _post(MOBILE_INFO, {"access_token": credentials["access_token"]})
            if isinstance(details, dict) and details.get("unionID") == union_id and details.get("openID") == info["open_id"]:
                phone = _phone(details.get("mobileNumber"))
        except (ValueError, OSError) as error:
            current_app.logger.warning("Huawei mobile number could not be read (%s)", type(error).__name__)
    return HuaweiIdentity(union_id, phone=phone, email=email, email_verified=email_verified)
