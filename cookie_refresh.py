"""Persist the freshest session cookie back to the GitHub Secret.

The BoxMineWorld session cookie only lives ~7 days. When the site rotates
or extends it during a run (Set-Cookie), the browser context holds the new
value; this module writes it back to the BOXMINEWORLD_SESSION_KEY secret
via the GitHub API so the next run starts with the latest cookie.

Needs a token in GH_SECRETS_TOKEN with Secrets read/write on this repo
(fine-grained PAT limited to this repository). The built-in GITHUB_TOKEN
cannot update secrets. Without the token we only warn (and TG-alert when
expiry is near). Cookie values are never logged.
"""
import base64
import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger("BoxMineWorld-AFK")
GH_TOKEN = os.getenv("GH_SECRETS_TOKEN", "").strip()
GH_REPO = os.getenv("GITHUB_REPOSITORY", "").strip()  # owner/repo, set by Actions
SECRET_NAME = os.getenv("COOKIE_SECRET_NAME", "BOXMINEWORLD_SESSION_KEY")


def _api(method, path, payload=None):
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {GH_TOKEN}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "boxmineworld-afk"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        return resp.status, json.loads(body) if body else {}


def update_github_secret(value):
    """Encrypt with the repo public key (libsodium sealed box) and PUT."""
    from nacl import encoding, public  # PyNaCl, installed by the workflow
    _, key = _api("GET", f"/repos/{GH_REPO}/actions/secrets/public-key")
    sealed = public.SealedBox(
        public.PublicKey(key["key"].encode(), encoding.Base64Encoder)
    ).encrypt(value.encode())
    status, _ = _api("PUT", f"/repos/{GH_REPO}/actions/secrets/{SECRET_NAME}",
                     {"encrypted_value": base64.b64encode(sealed).decode(),
                      "key_id": key["key_id"]})
    return status in (201, 204)


WRITE_INTERVAL = int(os.getenv("COOKIE_WRITE_INTERVAL_DAYS", "3")) * 86400


class CookieRefresher:
    def __init__(self, cookie_name, initial_value, notify_fn,
                 last_written=0, on_written=None):
        self.name = cookie_name
        self.last_saved = initial_value
        self.notify = notify_fn
        self.warned_no_token = False
        self.expires = None
        self.last_written = last_written or 0   # epoch, persisted in stats.json
        self.on_written = on_written            # callback(epoch) to persist it

    def check(self, context, page=None, force=False):
        """Compare browser cookie with last saved; persist if rotated."""
        try:
            cookies = context.cookies()
        except Exception:
            return
        cur = next((c for c in cookies if c.get("name") == self.name), None)
        if not cur or not cur.get("value"):
            return
        self.expires = cur.get("expires") or None
        exp_str = (datetime.fromtimestamp(self.expires, timezone.utc)
                   .strftime("%Y-%m-%d %H:%M UTC") if self.expires and self.expires > 0
                   else "未知")
        changed = cur["value"] != self.last_saved
        if not changed and not force:
            self._warn_if_expiring(exp_str, page)
            return
        # Throttle writes: at most once per WRITE_INTERVAL (default 3 days),
        # unless expiry is within 48h. Local checks stay cheap/frequent.
        expiring_soon = self.expires and 0 < self.expires - time.time() < 48 * 3600
        if not force and not expiring_soon and \
                time.time() - self.last_written < WRITE_INTERVAL:
            logger.info("Cookie 已轮换，距上次写回不足 3 天，本次跳过写回")
            return
        if not GH_TOKEN or not GH_REPO:
            if not self.warned_no_token:
                self.warned_no_token = True
                logger.warning("Cookie 已轮换但未配置 GH_SECRETS_TOKEN，无法自动更新 Secret；"
                               f"当前 Cookie 到期 {exp_str}")
                self.notify(page, "⚠️ BoxMineWorld Cookie 无法自动更新",
                            f"站点已轮换 Cookie，但未配置 GH_SECRETS_TOKEN，"
                            f"当前 Cookie 到期 {exp_str}，请手动更新 Secret。")
            return
        try:
            if update_github_secret(f"{self.name}={cur['value']}"):
                self.last_saved = cur["value"]
                self.last_written = time.time()
                if self.on_written:
                    self.on_written(self.last_written)
                logger.info(f"最新 Cookie 已写回 Secret {SECRET_NAME}，到期 {exp_str}")
            else:
                logger.warning("Cookie 写回 Secret 返回非成功状态")
        except Exception as e:
            logger.warning(f"Cookie 写回 Secret 失败: {type(e).__name__}")
            self.notify(page, "❌ BoxMineWorld Cookie 自动更新失败",
                        f"写回 Secret 失败（{type(e).__name__}），当前 Cookie 到期 {exp_str}。")

    def _warn_if_expiring(self, exp_str, page):
        if self.expires and 0 < self.expires - time.time() < 48 * 3600 \
                and not self.warned_no_token:
            self.warned_no_token = True
            logger.warning(f"Cookie 将在 48 小时内到期 ({exp_str}) 且未见轮换")
            self.notify(page, "⚠️ BoxMineWorld Cookie 即将到期",
                        f"到期 {exp_str}，且站点未轮换新 Cookie，请留意登录状态。")
