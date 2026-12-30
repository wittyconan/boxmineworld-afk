"""BoxMineWorld AFK - minimal core version.

Core only, following the original script's logic:
  email/password login -> open AFK page -> keep it alive for the run
  duration -> in the last 30 seconds of each countdown, watch for the
  Cloudflare challenge and click it through.

No counting, stats, TG or cookie handling.

2026-12-30 low-cost hardening (ideas from genguzzz/turnstile-solver and
Byparr, reimplemented): no fake Windows UA on Linux, locale/timezone
aligned to the egress IP, Turnstile clicked by container coordinates
(its iframe sits in a closed shadow root), token read via locator
instead of page JS, up to 4 clicks over a full 60s wait before giving
up, and no form submit while the token is still empty.

ENGINE=firefox swaps patchright Chromium for invisible-playwright
(patched Firefox, fingerprint set inside the engine, locale/timezone
auto-derived from the egress IP) - the Byparr route. ENGINE=patchright
keeps the Chromium path for A/B comparison.
"""
import json
from contextlib import contextmanager
import logging
import os
import re
import sys
import time
import urllib.request

from patchright.sync_api import sync_playwright

from node_link import setup_proxy, stop_proxy
from tg_notify import notify

logging.basicConfig(level=logging.INFO,
                    format="[%(asctime)s] [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("BoxMineWorld-AFK")

AFK_URL = os.getenv("AFK_URL", "https://boxmineworld.com/afk/")
RUN_MINUTES = int(os.getenv("RUN_MINUTES", "60"))
NODE_LINK = os.getenv("NODE_LINK", "").strip()
ENGINE = os.getenv("ENGINE", "firefox").strip().lower()
EMAIL = os.getenv("BOXMINEWORLD_EMAIL", "").strip()
PASSWORD = os.getenv("BOXMINEWORLD_PASSWORD", "")

TURNSTILE_INPUT = "input[name='cf-turnstile-response']"
# Country -> browser locale for the common egress locations; anything
# else falls back to en-US but keeps the egress timezone, which is the
# stronger signal.
LOCALE_BY_COUNTRY = {
    "AT": "de-AT", "DE": "de-DE", "CH": "de-CH", "NL": "nl-NL",
    "FR": "fr-FR", "GB": "en-GB", "US": "en-US", "CA": "en-CA",
    "AU": "en-AU", "SG": "en-SG", "JP": "ja-JP", "KR": "ko-KR",
    "HK": "zh-HK", "TW": "zh-TW", "CN": "zh-CN", "PL": "pl-PL",
    "ES": "es-ES", "IT": "it-IT", "SE": "sv-SE", "FI": "fi-FI",
}


def egress_geo(proxy):
    """Locale/timezone matching the egress IP, or {} if lookup fails.

    A mismatched timezone/locale is an easy automation tell, so align
    both to wherever the traffic actually exits (node or direct).
    """
    try:
        handlers = []
        if proxy and proxy.get("server"):
            handlers.append(urllib.request.ProxyHandler(
                {"http": proxy["server"], "https": proxy["server"]}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(
            "http://ip-api.com/json/?fields=status,countryCode,timezone",
            headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        if data.get("status") != "success":
            return {}
        geo = {}
        if data.get("timezone"):
            geo["timezone_id"] = data["timezone"]
        geo["locale"] = LOCALE_BY_COUNTRY.get(data.get("countryCode"), "en-US")
        logger.info("出口地区: %s, 时区 %s, 语言 %s",
                    data.get("countryCode"), geo.get("timezone_id"),
                    geo["locale"])
        return geo
    except Exception as e:
        logger.warning(f"出口地区查询失败，使用浏览器默认时区/语言: {e}")
        return {}


LIMIT_MARKERS = ("limit reached", "you reached the limit",
                 "can't earn more coins", "can’t earn more coins",
                 "cannot earn more coins")


def limit_reached(page):
    """True when the AFK page shows the daily-limit notice."""
    try:
        text = page.inner_text("body", timeout=3000).lower()
    except Exception:
        return False
    return any(marker in text for marker in LIMIT_MARKERS)


def exit_limit_reached(page):
    """Screenshot, TG-notify and report the daily limit. Returns 0."""
    logger.info("检测到 Limit reached，今天已达领取上限，立即退出")
    shot = "limit-reached.png"
    try:
        page.screenshot(path=shot)
    except Exception:
        shot = None
    notify("BoxMineWorld AFK：今天已达领取上限，已退出。", shot)
    return 0


def countdown_seconds(page):
    """Smallest MM:SS timer visible on the page, else None."""
    try:
        text = page.inner_text("body", timeout=3000)
    except Exception:
        return None
    vals = []
    for h, m, s in re.findall(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})", text):
        vals.append(int(h or 0) * 3600 + int(m) * 60 + int(s))
    vals = [v for v in vals if 0 < v <= 3600]
    return min(vals) if vals else None


def _widget_box(page):
    """Bounding box of the Turnstile widget container, or None.

    The checkbox iframe lives in a closed shadow root, so it is not
    reachable via frame_locator/page.frames. The hidden response input
    is in the light DOM; walk up its ancestors to the widget-sized div.
    """
    for depth in (1, 2, 3, 4):
        try:
            widget = page.locator(
                f"{TURNSTILE_INPUT} >> xpath=ancestor::div[{depth}]")
            if widget.count() == 0:
                continue
            box = widget.first.bounding_box(timeout=1000)
        except Exception:
            continue
        if box and box["width"] > 40 and 20 < box["height"] < 120:
            return box
    # Fallback: a plain (non-shadow) challenge iframe, if one exists.
    for frame in page.frames:
        url = frame.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            try:
                box = frame.frame_element().bounding_box()
            except Exception:
                box = None
            if box and box["width"] > 40 and box["height"] > 20:
                return box
    return None


def click_cf_challenge(page):
    """Click the Turnstile checkbox by container coordinates."""
    box = _widget_box(page)
    if not box:
        return False
    x = box["x"] + 25
    y = box["y"] + box["height"] / 2
    try:
        page.mouse.move(box["x"] + 120, box["y"] + 10, steps=8)
        page.wait_for_timeout(300)
        page.mouse.move(x, y, steps=8)
        page.mouse.down()
        page.wait_for_timeout(80)
        page.mouse.up()
    except Exception as e:
        logger.warning(f"点击 CF 验证框失败: {e}")
        return False
    logger.info(f"已点击 CF 验证框 (坐标, 容器 {box['width']:.0f}x{box['height']:.0f})")
    return True


def turnstile_token_len(page):
    """Token length via locator; -1 when the response input is absent.

    Reading through the locator avoids running page JS, which can
    disturb the challenge.
    """
    try:
        token = page.locator(TURNSTILE_INPUT)
        if token.count() == 0:
            return -1
        return len(token.first.input_value(timeout=1000))
    except Exception:
        return -1


def wait_turnstile(page, timeout_sec=60):
    """Wait for a Turnstile token, clicking the checkbox as needed.

    Returns True once a token exists. Clicks at most 4 times, ~6s
    apart, and never clicks again once a token is present.
    """
    deadline = time.time() + timeout_sec
    clicks = 0
    next_click = time.time() + 3
    while time.time() < deadline:
        if turnstile_token_len(page) > 0:
            logger.info("Turnstile 已通过 (点击 %d 次)", clicks)
            return True
        if clicks < 4 and time.time() >= next_click:
            if click_cf_challenge(page):
                clicks += 1
                logger.info("Turnstile 点击尝试 %d/4", clicks)
            next_click = time.time() + 6
        page.wait_for_timeout(1000)
    logger.warning(f"Turnstile token 长度: {turnstile_token_len(page)}"
                   f" (已点击 {clicks} 次, 等待 {timeout_sec}s)")
    return turnstile_token_len(page) > 0


def _type_into(page, selectors, text, label):
    """Type into the first matching field at a human-ish pace."""
    for sel in selectors:
        try:
            field = page.locator(sel).first
            field.click(timeout=3000)
            field.press_sequentially(text, delay=70, timeout=15000)
            return True
        except Exception:
            continue
    logger.error(f"{label}填写失败")
    return False


def try_login(page):
    """Email/password login."""
    if not EMAIL or not PASSWORD or EMAIL == "CHANGE_ME":
        logger.error("未配置 BOXMINEWORLD_EMAIL/PASSWORD，无法自动登录")
        return False
    logger.info("尝试邮箱密码登录 ...")
    if not _type_into(page, ("input[type='email']", "input[name*='email' i]",
                             "input[placeholder*='email' i]",
                             "input[type='text']"), EMAIL, "邮箱"):
        return False
    if not _type_into(page, ("input[type='password']",), PASSWORD, "密码"):
        return False
    passed = wait_turnstile(page, timeout_sec=60)
    if not passed and turnstile_token_len(page) == 0:
        # Widget rendered but never issued a token: submitting only
        # earns a "complete the captcha first" and burns the attempt.
        try:
            page.screenshot(path="login-failed.png")
            logger.info("已保存登录失败截图 login-failed.png")
        except Exception:
            pass
        logger.error("Turnstile 未通过，未提交登录表单")
        return False
    for sel in ("button[type='submit']", "button:has-text('Sign in')",
                "button:has-text('Log in')", "button:has-text('Login')"):
        try:
            page.click(sel, timeout=3000)
            break
        except Exception:
            continue
    page.wait_for_timeout(8000)
    if "/auth/sign-in" in page.url:
        try:
            text = page.inner_text("body", timeout=3000)
            logger.error("登录页提示: " + " ".join(text.split())[:400])
        except Exception:
            pass
        try:
            page.screenshot(path="login-failed.png")
            logger.info("已保存登录失败截图 login-failed.png")
        except Exception:
            pass
        logger.error("登录后仍在登录页（密码错或 Turnstile 未过）")
        return False
    page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    return "/auth/sign-in" not in page.url


@contextmanager
def open_page(proxy):
    """Yield a page from the selected engine, proxy already applied."""
    headless = os.getenv("HEADLESS", "true").lower() == "true"
    geo = egress_geo(proxy)  # log the egress region either way
    if ENGINE == "firefox":
        from invisible_playwright import InvisiblePlaywright
        logger.info("引擎: invisible-playwright (Firefox), headless=%s", headless)
        with InvisiblePlaywright(
                headless=headless, proxy=proxy, humanize=True,
                locale="auto", timezone="auto",
                viewport={"width": 1280, "height": 800}) as browser:
            yield browser.new_page()
    else:
        logger.info("引擎: patchright (Chrome), headless=%s", headless)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="chrome", headless=headless,
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--window-size=1280,800"])
            # No fake UA: real Linux Chrome identity, locale/timezone
            # aligned to the egress IP.
            context = browser.new_context(
                viewport={"width": 1280, "height": 800}, proxy=proxy, **geo)
            yield context.new_page()
            browser.close()


def main():
    if not EMAIL or not PASSWORD:
        logger.error("未配置 BOXMINEWORLD_EMAIL/PASSWORD")
        return 1
    try:
        proxy = setup_proxy(NODE_LINK)  # None = direct; raises if node unusable
    except Exception as e:
        logger.error(f"节点代理启动失败: {e}")
        return 1

    deadline = time.time() + RUN_MINUTES * 60
    last_cf_click = 0
    try:
        with open_page(proxy) as page:
            # Page says coins stop when tab hidden; keep it "visible".
            page.add_init_script(
                "Object.defineProperty(document,'visibilityState',"
                "{get:()=>'visible'});"
                "Object.defineProperty(document,'hidden',{get:()=>false});")
            page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            logger.info(f"已打开页面: {page.url}")
            if "/auth/sign-in" in page.url:
                if not try_login(page):
                    return 1
                logger.info(f"登录成功，已进入 AFK 页面: {page.url}")

            if limit_reached(page):
                return exit_limit_reached(page)

            while time.time() < deadline:
                if limit_reached(page):
                    return exit_limit_reached(page)
                if "/auth/sign-in" in page.url:
                    logger.error("运行中跳到登录页，登录失效，退出")
                    return 1
                remain = countdown_seconds(page)
                if remain is None:
                    page.wait_for_timeout(60000)
                elif remain > 30:
                    # Idle until the last 30 seconds; page JS keeps itself alive.
                    page.wait_for_timeout(min(remain - 30, 60) * 1000)
                else:
                    # Last 30 seconds: watch closely for the CF shield.
                    if (turnstile_token_len(page) <= 0
                            and time.time() - last_cf_click > 6):
                        if click_cf_challenge(page):
                            last_cf_click = time.time()
                    page.wait_for_timeout(2000)
            logger.info(f"挂满 {RUN_MINUTES} 分钟，正常结束")
            return 0
    finally:
        stop_proxy()


if __name__ == "__main__":
    sys.exit(main())
