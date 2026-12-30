"""BoxMineWorld AFK - minimal, Firefox engine only.

Login (email/password, Turnstile auto-passed by invisible-playwright)
-> AFK page -> idle until the last 30s of each countdown -> click the
CF challenge if it appears -> repeat until the page shows the daily
limit, then screenshot + TG notify + exit 0. No counting/stats.

Consumption notes: one page-text read per loop iteration (limit +
countdown parsed together); while the countdown is far off the loop
sleeps in a single stretch until 35s before it ends, so a ~13min
cycle costs only a handful of reads plus the tight last-30s watch.
"""
import logging
import os
import re
import sys
import time

from invisible_playwright import InvisiblePlaywright

from node_link import setup_proxy, stop_proxy
from tg_notify import notify

logging.basicConfig(level=logging.INFO,
                    format="[%(asctime)s] [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("BoxMineWorld-AFK")

AFK_URL = "https://boxmineworld.com/afk/"
NODE_LINK = os.getenv("NODE_LINK", "").strip()
EMAIL = os.getenv("BOXMINEWORLD_EMAIL", "").strip()
PASSWORD = os.getenv("BOXMINEWORLD_PASSWORD", "")
TURNSTILE_INPUT = "input[name='cf-turnstile-response']"
LIMIT_MARKERS = ("limit reached", "you reached the limit",
                 "can't earn more coins", "can’t earn more coins",
                 "cannot earn more coins")
TIMER_RE = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})")


def page_state(page):
    """(limit_reached, countdown_seconds) from a single text read."""
    try:
        text = page.inner_text("body", timeout=3000)
    except Exception:
        return False, None
    low = text.lower()
    limit = any(marker in low for marker in LIMIT_MARKERS)
    vals = [int(h or 0) * 3600 + int(m) * 60 + int(s)
            for h, m, s in TIMER_RE.findall(text)]
    vals = [v for v in vals if 0 < v <= 3600]
    return limit, (min(vals) if vals else None)


def exit_limit_reached(page):
    logger.info("检测到 Limit reached，今天已达领取上限，立即退出")
    shot = "limit-reached.png"
    try:
        page.screenshot(path=shot)
    except Exception:
        shot = None
    notify("BoxMineWorld AFK：今天已达领取上限，已退出。", shot)
    return 0


def _widget_box(page):
    """Turnstile container box via the hidden input's ancestors.

    The checkbox iframe sits in a closed shadow root; the response
    input is in the light DOM, so walk up to the widget-sized div.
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
    return None


def click_cf_challenge(page):
    box = _widget_box(page)
    if not box:
        return False
    x, y = box["x"] + 25, box["y"] + box["height"] / 2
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
    logger.info(f"已点击 CF 验证框 (容器 {box['width']:.0f}x{box['height']:.0f})")
    return True


def token_len(page):
    """Turnstile token length via locator; -1 when input absent."""
    try:
        token = page.locator(TURNSTILE_INPUT)
        if token.count() == 0:
            return -1
        return len(token.first.input_value(timeout=1000))
    except Exception:
        return -1


def wait_turnstile(page, timeout_sec=60):
    """Wait for a token; at most 4 clicks, ~6s apart, none once passed."""
    deadline = time.time() + timeout_sec
    clicks = 0
    next_click = time.time() + 3
    while time.time() < deadline:
        if token_len(page) > 0:
            logger.info("Turnstile 已通过 (点击 %d 次)", clicks)
            return True
        if clicks < 4 and time.time() >= next_click:
            if click_cf_challenge(page):
                clicks += 1
                logger.info("Turnstile 点击尝试 %d/4", clicks)
            next_click = time.time() + 6
        page.wait_for_timeout(1000)
    logger.warning(f"Turnstile token 长度: {token_len(page)}"
                   f" (已点击 {clicks} 次, 等待 {timeout_sec}s)")
    return token_len(page) > 0


def _type_into(page, selectors, text, label):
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


def _login_failed(page, why):
    try:
        page.screenshot(path="login-failed.png")
    except Exception:
        pass
    logger.error(why)
    return False


def try_login(page):
    if not EMAIL or not PASSWORD or EMAIL == "CHANGE_ME":
        return _login_failed(page, "未配置 BOXMINEWORLD_EMAIL/PASSWORD")
    logger.info("尝试邮箱密码登录 ...")
    if not _type_into(page, ("input[type='email']", "input[name*='email' i]",
                             "input[placeholder*='email' i]",
                             "input[type='text']"), EMAIL, "邮箱"):
        return False
    if not _type_into(page, ("input[type='password']",), PASSWORD, "密码"):
        return False
    if not wait_turnstile(page) and token_len(page) == 0:
        return _login_failed(page, "Turnstile 未通过，未提交登录表单")
    for sel in ("button[type='submit']", "button:has-text('Sign in')",
                "button:has-text('Log in')", "button:has-text('Login')"):
        try:
            page.click(sel, timeout=3000)
            break
        except Exception:
            continue
    page.wait_for_timeout(8000)
    if "/auth/sign-in" in page.url:
        return _login_failed(page, "登录后仍在登录页（密码错或 Turnstile 未过）")
    page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    return "/auth/sign-in" not in page.url


def main():
    if not EMAIL or not PASSWORD:
        logger.error("未配置 BOXMINEWORLD_EMAIL/PASSWORD")
        return 1
    try:
        proxy = setup_proxy(NODE_LINK)  # raises if the node is unusable
    except Exception as e:
        logger.error(f"节点代理启动失败: {e}")
        return 1

    last_cf_click = 0
    no_timer = 0
    try:
        with InvisiblePlaywright(
                headless=False, proxy=proxy, humanize=True,
                locale="auto", timezone="auto",
                viewport={"width": 1280, "height": 800}) as browser:
            page = browser.new_page()
            # Coins stop when the tab is hidden; keep it "visible".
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

            while True:  # until the daily limit; workflow timeout is the cap
                limit, remain = page_state(page)
                if limit:
                    return exit_limit_reached(page)
                if "/auth/sign-in" in page.url:
                    logger.error("运行中跳到登录页，登录失效，退出")
                    return 1
                if remain is None:
                    # Between cycles / page hiccup: re-check soon, and
                    # reload if no timer shows for a full minute.
                    no_timer += 1
                    if no_timer >= 6:
                        logger.warning("60 秒未读到倒计时，刷新 AFK 页")
                        page.goto(AFK_URL, wait_until="domcontentloaded",
                                  timeout=60000)
                        page.wait_for_timeout(5000)
                        no_timer = 0
                    else:
                        page.wait_for_timeout(10000)
                elif remain > 35:
                    no_timer = 0
                    # One long sleep; the limit can only appear after a
                    # coin lands, i.e. at countdown end.
                    page.wait_for_timeout((remain - 35) * 1000)
                else:
                    no_timer = 0
                    if (token_len(page) <= 0
                            and time.time() - last_cf_click > 6):
                        if click_cf_challenge(page):
                            last_cf_click = time.time()
                    page.wait_for_timeout(2000)
    finally:
        stop_proxy()


if __name__ == "__main__":
    sys.exit(main())
