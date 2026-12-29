"""Telegram notifications with screenshot. Never raises, never logs the token."""
import logging
import os
import urllib.parse
import urllib.request
import uuid

logger = logging.getLogger("BoxMineWorld-AFK")
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()


def _post(method, data, files=None):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}"
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for key, value in data.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{key}"\r\n\r\n{value}\r\n').encode()
        for key, (filename, content) in files.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{key}"; filename="{filename}"\r\n'
                     f"Content-Type: image/png\r\n\r\n").encode() + content + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(
            url, data=urllib.parse.urlencode(data).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status == 200


def notify(text, screenshot_path=None):
    """Send text, or photo+caption when a screenshot file exists.

    Falls back to plain text if the photo upload fails. No-op (with a log
    line) when TG_BOT_TOKEN / TG_CHAT_ID are not configured.
    """
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        logger.info("TG 未配置 (TG_BOT_TOKEN/TG_CHAT_ID)，跳过通知: %s", text.splitlines()[0])
        return False
    try:
        if screenshot_path and os.path.isfile(screenshot_path):
            with open(screenshot_path, "rb") as f:
                content = f.read()
            if content and _post("sendPhoto",
                                 {"chat_id": TG_CHAT_ID, "caption": text[:1024]},
                                 {"photo": ("afk.png", content)}):
                return True
            logger.warning("TG 截图发送失败，改发纯文本")
        return _post("sendMessage", {"chat_id": TG_CHAT_ID, "text": text[:4096]})
    except Exception as e:
        logger.warning("TG 通知发送失败: %s", type(e).__name__)
        return False
