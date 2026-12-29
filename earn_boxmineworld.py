"""BoxMineWorld AFK - minimal core version.

Core only, following the original script's logic:
  inject session cookie -> open AFK page -> keep it alive for the run
  duration -> in the last 30 seconds of each countdown, watch for the
  Cloudflare challenge and click it through.

Removed: coin counting, stats, TG notifications, cookie write-back,
WebSocket parsing. Cookie expires in ~7 days; update the Secret manually.
"""
import logging
import os
import re
import sys
import time

from playwright.sync_api import sync_playwright

from node_link import setup_proxy, stop_proxy

logging.basicConfig(level=logging.INFO,
                    format="[%(asctime)s] [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("BoxMineWorld-AFK")

AFK_URL = os.getenv("AFK_URL", "https://boxmineworld.com/afk/")
RUN_MINUTES = int(os.getenv("RUN_MINUTES", "60"))
NODE_LINK = os.getenv("NODE_LINK", "").strip()

_raw = os.getenv("BOXMINEWORLD_SESSION_KEY", "").strip()
if "=" in _raw:
    COOKIE_NAME, SESSION_KEY = (x.strip() for x in _raw.split("=", 1))
else:
    COOKIE_NAME, SESSION_KEY = "__DONT_SHARE_BOXMINE_SECURE_KEY__", _raw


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


def click_cf_challenge(page):
    """Click the Cloudflare/Turnstile checkbox if present."""
    for frame in page.frames:
        url = frame.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            for sel in ("input[type='checkbox']", "label", "body"):
                try:
                    frame.click(sel, timeout=2000)
                    logger.info("已点击 CF 验证框")
                    return True
                except Exception:
                    continue
    return False


def main():
    if not SESSION_KEY:
        logger.error("未配置 BOXMINEWORLD_SESSION_KEY")
        return 1
    logger.info(f"Cookie 名: {COOKIE_NAME}，值长度: {len(SESSION_KEY)}")
    try:
        proxy = setup_proxy(NODE_LINK)  # None = direct; raises if node unusable
    except Exception as e:
        logger.error(f"节点代理启动失败: {e}")
        return 1

    deadline = time.time() + RUN_MINUTES * 60
    last_cf_click = 0
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-blink-features=AutomationControlled"])
            context = browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/125.0.0.0 Safari/537.36"),
                viewport={"width": 1280, "height": 800}, proxy=proxy)
            context.add_cookies([{
                "name": COOKIE_NAME, "value": SESSION_KEY,
                "domain": ".boxmineworld.com", "path": "/",
                "httpOnly": True, "secure": True}])
            page = context.new_page()
            # Page says coins stop when tab hidden; keep it "visible".
            page.add_init_script(
                "Object.defineProperty(document,'visibilityState',"
                "{get:()=>'visible'});"
                "Object.defineProperty(document,'hidden',{get:()=>false});")
            page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            logger.info(f"已打开 AFK 页面: {page.url}")
            if "/auth/sign-in" in page.url:
                logger.error("跳到登录页，Cookie 已失效，请更新 Secret")
                return 1

            while time.time() < deadline:
                if "/auth/sign-in" in page.url:
                    logger.error("运行中跳到登录页，Cookie 失效，退出")
                    return 1
                remain = countdown_seconds(page)
                if remain is None:
                    page.wait_for_timeout(60000)
                elif remain > 30:
                    # Idle until the last 30 seconds; page JS keeps itself alive.
                    page.wait_for_timeout(min(remain - 30, 300) * 1000)
                else:
                    # Last 30 seconds: watch closely for the CF shield.
                    if time.time() - last_cf_click > 10:
                        if click_cf_challenge(page):
                            last_cf_click = time.time()
                    page.wait_for_timeout(3000)
            logger.info(f"挂满 {RUN_MINUTES} 分钟，正常结束")
            browser.close()
            return 0
    finally:
        stop_proxy()


if __name__ == "__main__":
    sys.exit(main())
