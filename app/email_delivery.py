"""Send Questly verification emails through an authenticated SMTP relay."""

import smtplib
import ssl
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from flask import current_app


SMTP_FIELDS = ("HOST", "PORT", "USERNAME", "PASSWORD", "FROM")


def enabled():
    config = current_app.config
    port = config["EMAIL_SMTP_PORT"]
    return all(config[f"EMAIL_SMTP_{key}"] for key in SMTP_FIELDS) and port.isdecimal() and 1 <= int(port) <= 65535


def send(payload):
    host, port, username, password, sender = [current_app.config[f"EMAIL_SMTP_{key}"] for key in SMTP_FIELDS]
    port = int(port)
    message = EmailMessage()
    message["From"] = Address(display_name="Questly", addr_spec=sender)
    message["To"] = Address(addr_spec=payload["destination"])
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    if payload["purpose"] in ("registration", "activation"):
        message["Subject"] = "Questly 注册验证码"
        body = f"你的 Questly 注册验证码为 {payload['code']}。\n验证码 10 分钟内有效。"
    elif payload["purpose"] == "password-reset":
        message["Subject"] = "Questly 找回密码验证码"
        body = (f"你正在重置 Questly 登录密码，验证码为 {payload['code']}。\n"
                "请在 10 分钟内返回申请验证码的页面完成重置。请勿将验证码提供给任何人。")
    elif payload["purpose"] == "activation-link":
        message["Subject"] = "激活你的 Questly 账号"
        body = f"请打开下方链接并激活账号。链接 24 小时内有效。\n\n{payload['link']}"
    else:
        message["Subject"] = "Questly 邮箱验证"
        body = f"请打开下方链接并确认邮箱。链接 10 分钟内有效。\n\n{payload['link']}"
    message.set_content(body + "\n\n如果你没有发起此操作，可以忽略本邮件。")

    context = ssl.create_default_context()
    if port == 465:
        connection = smtplib.SMTP_SSL(host, port, context=context, timeout=8)
    else:
        connection = smtplib.SMTP(host, port, timeout=8)
    with connection as relay:
        if port != 465:
            relay.starttls(context=context)
        relay.login(username, password)
        relay.send_message(message)
