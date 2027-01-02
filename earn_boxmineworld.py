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
from datetime import datetime
from zoneinfo import ZoneInfo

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
TIMER_ALT_RE = re.compile(r"(\d{1,3})\s*m(?:in(?:utes?)?)?\s*(\d{1,2})\s*s", re.I)
DIAG_KEYS = ("earn", "balance", "paused", "ad block", "coin", "%")
EARNED_RE = re.compile(r"earned this session\s*\+?(\d+)", re.I)
BALANCE_RE = re.compile(r"balance\s*([\d,]+(?:\.\d+)?)", re.I)
BEIJING = ZoneInfo("Asia/Shanghai")

# Run report (last-run.txt, overwritten daily): start/end + claimed.
RUN = {"start": datetime.now(BEIJING), "status": "运行中",
       "earned0": None, "earned_max": None,
       "balance0": None, "balance_last": None}


def claimed():
    if RUN["earned_max"] is not None and RUN["earned0"] is not None:
        return RUN["earned_max"] - RUN["earned0"]
    if RUN["balance_last"] is not None and RUN["balance0"] is not None:
        return round(RUN["balance_last"] - RUN["balance0"])
    return 0


DAILY_LIMIT = 8  # user-confirmed 2026-12-31


def today_total():
    """Coins earned today: this session plus any earlier record today.

    At the limit the day total is the cap, even if this session only
    earned the last coin after a restart.
    """
    total = claimed()
    try:
        with open("last-run.txt", encoding="utf-8") as f:
            recorded = f.read()
        if f"{datetime.now(BEIJING):%Y-%m-%d}" in recorded:
            m = re.search(r"共计领取: (\d+) 点", recorded)
            if m:
                total += int(m.group(1))
    except Exception:
        pass
    return max(total, DAILY_LIMIT)


def write_report():
    if RUN.get("skip_report"):
        return
    end = datetime.now(BEIJING)
    secs = int((end - RUN["start"]).total_seconds())
    text = (
        "BoxMineWorld AFK 每日记录（仅保留最后一天）\n"
        f"开始时间: {RUN['start']:%Y-%m-%d %H:%M:%S}（北京时间）\n"
        f"完成时间: {end:%Y-%m-%d %H:%M:%S}（北京时间）\n"
        f"运行时长: {secs // 3600}小时{secs % 3600 // 60}分{secs % 60}秒\n"
        f"共计领取: {claimed()} 点\n"
        f"状态: {RUN['status']}\n")
    try:
        with open("last-run.txt", "w", encoding="utf-8") as f:
            f.write(text)
        logger.info("已写 last-run.txt: 领取 %d 点, 状态 %s",
                    claimed(), RUN["status"])
    except Exception as e:
        logger.warning(f"写 last-run.txt 失败: {e}")


def page_state(page):
    """(limit_reached, countdown_seconds) from a single text read.

    Also tracks Earned/Balance from the same read for the daily report.
    """
    try:
        text = page.inner_text("body", timeout=3000)
    except Exception:
        return False, None
    low = text.lower()
    limit = any(marker in low for marker in LIMIT_MARKERS)
    vals = [int(h or 0) * 3600 + int(m) * 60 + int(s)
            for h, m, s in TIMER_RE.findall(text)]
    vals += [int(m) * 60 + int(sec) for m, sec in TIMER_ALT_RE.findall(text)]
    vals = [v for v in vals if 0 < v <= 3600]
    if not vals and not limit:
        # Timer format may have changed; log the earning-related lines
        # once in a while so the next format can be parsed from logs.
        now = time.time()
        if now - RUN.get("diag_at", 0) > 1800:
            RUN["diag_at"] = now
            lines = [ln.strip() for ln in text.splitlines()
                     if any(k in ln.lower() for k in DIAG_KEYS)]
            logger.info("未读到倒计时，页面关键行: %s",
                        " | ".join(lines[:8])[:400])
    m = EARNED_RE.search(text)
    if m:
        earned = int(m.group(1))
        if RUN["earned0"] is None:
            RUN["earned0"] = earned
        RUN["earned_max"] = max(RUN["earned_max"] or earned, earned)
    m = BALANCE_RE.search(text)
    if m:
        balance = float(m.group(1).replace(",", ""))
        if RUN["balance0"] is None:
            RUN["balance0"] = balance
        RUN["balance_last"] = balance
    RUN["paused"] = "paused" in low
    return limit, (min(vals) if vals else None)


def accept_cookies(page):
    """Click the cookie-consent accept button if the dialog is showing.

    Earning pauses until advertising cookies are accepted. The dialog
    button is "Accept and continue" (Customize -> "Accept all");
    it may render a few seconds after the page, so retry briefly.
    """
    for _ in range(6):
        try:
            clicked = page.evaluate("""() => {
              const els = [...document.querySelectorAll(
                'button, a, [role=button], input[type=button]')];
              const el = els.find(e => {
                const t = (e.innerText || e.value || '')
                  .trim().toLowerCase();
                return e.offsetParent !== null &&
                  (t.startsWith('accept') || t === 'agree' ||
                   t === 'allow all');
              });
              if (el) { el.click(); return el.innerText.trim(); }
              return null;
            }""")
        except Exception as e:
            logger.warning(f"cookie 同意点击失败: {e}")
            return False
        if clicked:
            logger.info(f"已点击 cookie 同意按钮: {clicked}")
            page.wait_for_timeout(2000)
            return True
        page.wait_for_timeout(1500)
    return False


def limit_screenshot(page, path):
    """Screenshot only the Limit/Earned text area, not the whole page.

    Locates the actual text nodes and clips the union of their rects;
    element screenshots grabbed decorative overlays before.
    """
    try:
        clip = page.evaluate("""() => {
          const rectOf = (txt) => {
            const walker = document.createTreeWalker(
              document.body, NodeFilter.SHOW_TEXT);
            let node;
            while (node = walker.nextNode()) {
              if (node.nodeValue.toLowerCase().includes(txt)) {
                const range = document.createRange();
                range.selectNodeContents(node);
                const r = range.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return r;
              }
            }
            return null;
          };
          const a = rectOf('limit reached');
          if (!a) return null;
          a && window.scrollBy(0, a.top - window.innerHeight / 2);
          return new Promise(resolve => setTimeout(() => {
            const r1 = rectOf('limit reached');
            const r2 = rectOf('earned this session');
            if (!r1) return resolve(null);
            let x = r1.left, y = r1.top;
            let x2 = r1.right, y2 = r1.bottom;
            if (r2) {
              x = Math.min(x, r2.left); y = Math.min(y, r2.top);
              x2 = Math.max(x2, r2.right); y2 = Math.max(y2, r2.bottom);
            }
            const pad = 24;
            x = Math.max(0, x - pad); y = Math.max(0, y - pad);
            x2 = Math.min(window.innerWidth, x2 + pad);
            y2 = Math.min(window.innerHeight, y2 + pad);
            resolve({x: x, y: y, width: x2 - x, height: y2 - y});
          }, 400));
        }""")
        if clip and clip["width"] > 50 and clip["height"] > 20:
            page.screenshot(path=path, clip=clip)
            return
        logger.warning(f"局部截图定位异常 clip={clip}，改整页")
    except Exception as e:
        logger.warning(f"局部截图失败，改整页: {e}")
    page.screenshot(path=path)


def exit_limit_reached(page):
    elapsed = (datetime.now(BEIJING) - RUN["start"]).total_seconds()
    if claimed() == 0 and elapsed < 600:
        # Limit already reached at entry. If last-run.txt already
        # records today, this is a duplicate trigger: skip everything.
        # Otherwise fall through so today still gets a report + TG.
        try:
            with open("last-run.txt", encoding="utf-8") as f:
                recorded = f.read()
        except Exception:
            recorded = ""
        if f"{datetime.now(BEIJING):%Y-%m-%d}" in recorded:
            logger.info("已达上限且今日已有记录（重复触发），跳过通知与报告")
            RUN["skip_report"] = True
            return 0
        logger.info("已达上限但今日尚无记录，补写报告与通知")
    logger.info("检测到 Limit reached，今天已达领取上限，立即退出")
    shot = "limit-reached.png"
    try:
        limit_screenshot(page, shot)
    except Exception:
        shot = None
    RUN["status"] = "已达每日上限"
    notify(f"BoxMineWorld AFK：今天已达领取上限，"
           f"今天共领取 {today_total()} 点，已退出。", shot)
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
    for _ in range(16):
        if "/auth/sign-in" not in page.url:
            break
        page.wait_for_timeout(500)
    if "/auth/sign-in" in page.url:
        return _login_failed(page, "登录后仍在登录页（密码错或 Turnstile 未过）")
    page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    return "/auth/sign-in" not in page.url


def main():
    if not EMAIL or not PASSWORD:
        logger.error("未配置 BOXMINEWORLD_EMAIL/PASSWORD")
        RUN["status"] = "失败：未配置账密"
        write_report()
        return 1
    try:
        proxy = setup_proxy(NODE_LINK)  # raises if the node is unusable
    except Exception as e:
        logger.error(f"节点代理启动失败: {e}")
        RUN["status"] = "失败：节点代理启动失败"
        write_report()
        return 1

    last_cf_click = 0
    last_claimed = 0
    last_progress = time.time()  # last time a coin landed
    run_started = time.time()
    last_consent_try = 0
    try:
        with InvisiblePlaywright(
                headless=False, proxy=proxy, humanize=True,
                locale="auto", timezone="auto",
                # Site pauses earning when the browser sends the Global
                # Privacy Control signal (2027-01-02: 5h20m, 0 coins).
                extra_prefs={
                    "privacy.globalprivacycontrol.enabled": False,
                    "privacy.globalprivacycontrol.functionality.enabled":
                        False,
                },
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
                    RUN["status"] = "失败：登录未成功"
                    return 1
                logger.info(f"登录成功，已进入 AFK 页面: {page.url}")
            if accept_cookies(page):
                # Paused state only clears after a reload post-consent.
                page.goto(AFK_URL, wait_until="domcontentloaded",
                          timeout=60000)
                page.wait_for_timeout(5000)

            while True:  # until the daily limit, with hard caps below
                if time.time() - run_started > 3 * 3600:
                    logger.error("运行超过 3 小时未达上限，退出")
                    RUN["status"] = "失败：超过3小时未达上限"
                    notify(f"BoxMineWorld AFK：运行超过 3 小时未达上限，"
                           f"今天共领取 {today_total()} 点，已退出。")
                    return 1
                if time.time() - last_progress > 50 * 60:
                    logger.error("50 分钟未领取到币，退出")
                    RUN["status"] = "失败：50分钟未领取"
                    notify(f"BoxMineWorld AFK：50 分钟未领取到币"
                           f"（页面可能 Paused），今天共领取 "
                           f"{claimed()} 点，已退出。")
                    return 1
                limit, remain = page_state(page)
                if RUN.get("paused") and time.time() - last_consent_try > 120:
                    last_consent_try = time.time()
                    accept_cookies(page)
                    page.goto(AFK_URL, wait_until="domcontentloaded",
                              timeout=60000)
                    page.wait_for_timeout(5000)
                if limit:
                    return exit_limit_reached(page)
                if "/auth/sign-in" in page.url:
                    logger.error("运行中跳到登录页，登录失效，退出")
                    RUN["status"] = "失败：运行中登录失效"
                    return 1
                if claimed() > last_claimed:
                    last_claimed = claimed()
                    last_progress = time.time()
                    logger.info(f"已领取 {last_claimed} 点")
                if remain is None:
                    # No readable countdown (format change / paused UI)
                    # but coins may still land server-side: poll quietly
                    # and only reload if no coin for 25 minutes (stuck).
                    if (token_len(page) <= 0
                            and time.time() - last_cf_click > 6):
                        if click_cf_challenge(page):
                            last_cf_click = time.time()
                    if time.time() - last_progress > 1500:
                        logger.warning("25 分钟未领取且无倒计时，刷新 AFK 页")
                        page.goto(AFK_URL, wait_until="domcontentloaded",
                                  timeout=60000)
                        page.wait_for_timeout(5000)
                        last_progress = time.time()
                    else:
                        page.wait_for_timeout(30000)
                elif remain > 35:
                    # One long sleep; the limit can only appear after a
                    # coin lands, i.e. at countdown end.
                    page.wait_for_timeout((remain - 35) * 1000)
                else:
                    if (token_len(page) <= 0
                            and time.time() - last_cf_click > 6):
                        if click_cf_challenge(page):
                            last_cf_click = time.time()
                    page.wait_for_timeout(2000)
    finally:
        write_report()
        stop_proxy()


if __name__ == "__main__":
    sys.exit(main())
