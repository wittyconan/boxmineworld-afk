"""BoxMineWorld AFK - minimal core version.

Core only, following the original script's logic:
  email/password login -> open AFK page -> keep it alive for the run
  duration -> in the last 30 seconds of each countdown, watch for the
  Cloudflare challenge and click it through.

No counting, stats, TG or cookie handling.
"""
import logging
import os
import re
import sys
import time

from patchright.sync_api import sync_playwright

from node_link import setup_proxy, stop_proxy

logging.basicConfig(level=logging.INFO,
                    format="[%(asctime)s] [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("BoxMineWorld-AFK")

AFK_URL = os.getenv("AFK_URL", "https://boxmineworld.com/afk/")
RUN_MINUTES = int(os.getenv("RUN_MINUTES", "60"))
NODE_LINK = os.getenv("NODE_LINK", "").strip()
EMAIL = os.getenv("BOXMINEWORLD_EMAIL", "").strip()
PASSWORD = os.getenv("BOXMINEWORLD_PASSWORD", "")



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
    try:
        frame = page.frame_locator(
            "iframe[src*='challenges.cloudflare.com']").first
        frame.locator("body").click(position={"x": 25, "y": 25},
                                    timeout=5000)
        logger.info("已点击 CF 验证框 (frame_locator)")
        return True
    except Exception as e:
        logger.warning(f"frame_locator 点击失败: {e}")
    for frame in page.frames:
        url = frame.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            try:
                box = frame.frame_element().bounding_box()
                if box:
                    page.mouse.move(box["x"] + 20, box["y"] + box["height"] / 2,
                                    steps=15)
                    page.wait_for_timeout(800)
                    page.mouse.click(box["x"] + 20, box["y"] + box["height"] / 2)
                    logger.info(f"已点击 CF 验证框 (坐标, iframe {box['width']:.0f}x{box['height']:.0f})")
                    return True
            except Exception:
                pass
    return False

def turnstile_token_len(page):
    try:
        return page.evaluate(
            "() => { const el = document.querySelector("
            "'input[name=cf-turnstile-response]');"
            " return el ? el.value.length : -1; }")
    except Exception:
        return -1

def try_login(page):
    """Email/password login."""
    if not EMAIL or not PASSWORD or EMAIL == "CHANGE_ME":
        logger.error("未配置 BOXMINEWORLD_EMAIL/PASSWORD，无法自动登录")
        return False
    logger.info("尝试邮箱密码登录 ...")
    filled = False
    for sel in ("input[type='email']", "input[name*='email' i]",
                "input[placeholder*='email' i]", "input[type='text']"):
        try:
            page.fill(sel, EMAIL, timeout=3000)
            filled = True
            break
        except Exception:
            continue
    try:
        page.fill("input[type='password']", PASSWORD, timeout=5000)
    except Exception:
        filled = False
    if not filled:
        logger.error("登录表单填写失败")
        return False
    # Wait for Turnstile to pass on its own; click only if no token yet.
    for i in range(10):
        page.wait_for_timeout(3000)
        if turnstile_token_len(page) > 0:
            logger.info("Turnstile 已通过")
            break
        if i == 2:
            click_cf_challenge(page)
    else:
        logger.warning(f"Turnstile token 长度: {turnstile_token_len(page)}")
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
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel='chrome',
                headless=os.getenv('HEADLESS', 'true').lower() == 'true',
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-blink-features=AutomationControlled",
                      "--lang=en-US"])
            context = browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/125.0.0.0 Safari/537.36"),
                viewport={"width": 1280, "height": 800}, proxy=proxy,
                locale="en-US", timezone_id="Europe/Vienna")
            page = context.new_page()
            # Page says coins stop when tab hidden; keep it "visible".
            page.add_init_script(
                "Object.defineProperty(document,'visibilityState',"
                "{get:()=>'visible'});"
                "Object.defineProperty(document,'hidden',{get:()=>false});"
                "Object.defineProperty(navigator,'webdriver',"
                "{get:()=>undefined});"
                "Object.defineProperty(navigator,'languages',"
                "{get:()=>['en-US','en']});")
            page.goto(AFK_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            logger.info(f"已打开页面: {page.url}")
            if "/auth/sign-in" in page.url:
                if not try_login(page):
                    return 1
                logger.info(f"登录成功，已进入 AFK 页面: {page.url}")

            while time.time() < deadline:
                if "/auth/sign-in" in page.url:
                    logger.error("运行中跳到登录页，登录失效，退出")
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
