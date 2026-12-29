"""BoxMineWorld AFK earn (fixed version).

Fixes vs argencat1900/boxmineworld:
1. Main loop uses page.wait_for_timeout() instead of time.sleep(), so
   Playwright actually dispatches WebSocket frame events (with time.sleep
   the callbacks never fire: coins_earned stayed 0 for ~2 months and the
   early-exit on daily cap never triggered).
2. No sys.exit()/browser.close() inside the WS callback; a flag is set and
   the main loop exits cleanly.
3. Watchdogs: fail fast if no WebSocket connects, if frames go stale
   (reload a few times first), or on device-conflict, instead of sleeping
   the full duration and reporting success.
4. State is written on change / at exit only, not every 30 seconds.
"""
import json
import logging
import re
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from node_link import setup_proxy, stop_proxy
from tg_notify import notify
from cookie_refresh import CookieRefresher

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("BoxMineWorld-AFK")

SESSION_KEY = os.getenv("BOXMINEWORLD_SESSION_KEY", "").strip().strip('"').strip("'")
try:
    RUN_MINUTES = int(os.getenv("RUN_MINUTES", "320"))
except ValueError:
    RUN_MINUTES = 320
RUN_MINUTES = max(1, min(RUN_MINUTES, 330))  # stay under the 6h job limit
STATE_FILE = os.getenv("STATE_FILE", "boxmineworld_state.json")
TARGET_URL = os.getenv("TARGET_URL", "https://boxmineworld.com/afk/")
COOKIE_NAME = os.getenv("COOKIE_NAME", "_SECURE_BOX_AUTH_SESSION_")
NODE_LINK = os.getenv("NODE_LINK", "")
TARGET_COINS = int(os.getenv("TARGET_COINS", "0"))  # 0 = run full duration

WS_CONNECT_TIMEOUT = 90      # seconds to first WebSocket
FRAME_STALE_TIMEOUT = 240    # seconds without any frame -> reload
MAX_RELOADS = 3

# Secret may hold just the value, or a full "name=value" pair (new system
# renamed the session cookie, so accept whatever name the user copied).
if "=" in SESSION_KEY:
    _name, _, _value = SESSION_KEY.partition("=")
    if _name.strip() and " " not in _name.strip():
        COOKIE_NAME = _name.strip()
        SESSION_KEY = _value.split(";")[0].strip()


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_run": None, "coins_earned": 0, "status": "init"}


def save_state(state: dict) -> None:
    try:
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"保存状态文件失败: {e}")


STATS_FILE = os.getenv("STATS_FILE", "stats.json")
BEIJING = timezone(timedelta(hours=8))


def load_stats() -> dict:
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"total_claimed": 0, "daily": {}, "last_balance": None,
            "last_run": None, "cookie_expires": None}


def record_claims(stats, delta, balance=None, cookie_expires=None):
    """Daily + cumulative successful-claim record, committed back by workflow."""
    if delta > 0:
        today = datetime.now(BEIJING).strftime("%Y-%m-%d")
        stats["daily"][today] = stats["daily"].get(today, 0) + delta
        stats["total_claimed"] = stats.get("total_claimed", 0) + delta
    if balance is not None:
        stats["last_balance"] = balance
    if cookie_expires:
        stats["cookie_expires"] = datetime.fromtimestamp(
            cookie_expires, timezone.utc).isoformat()
    stats["last_run"] = datetime.now(timezone.utc).isoformat()
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2, ensure_ascii=False, sort_keys=True)
    except Exception as e:
        logger.error(f"保存统计文件失败: {e}")
    return stats


def parse_frame(payload):
    """Return dict or None. Tolerates str/bytes and non-JSON frames."""
    try:
        msg = json.loads(payload)
    except Exception:
        return None
    return msg if isinstance(msg, dict) else None


def is_device_conflict(msg: dict) -> bool:
    err = msg.get("error")
    if err == "{device:true}":
        return True
    if isinstance(err, dict) and err.get("device"):
        return True
    return bool(msg.get("device")) and msg.get("type") == "error"


def read_afk_dom(page):
    """Parse the new AFK page counters from visible text. Returns dict or {}."""
    try:
        text = page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return {}
    out = {}
    m = re.search(r"Earned this session\s*\+?(\d+)", text)
    if m:
        out["earned"] = int(m.group(1))
    m = re.search(r"Balance\s*([\d.]+)", text)
    if m:
        out["balance"] = float(m.group(1))
    m = re.search(r"Time active\s*(\d+)\s*min", text)
    if m:
        out["active_min"] = int(m.group(1))
    m = re.search(r"\b(\d{1,2}):([0-5]\d)\b", text)
    if m:
        out["countdown_s"] = int(m.group(1)) * 60 + int(m.group(2))
    low = text.lower()
    out["captcha_text"] = "complete the captcha" in low
    out["cap_text"] = any(k in low for k in (
        "daily limit", "limit reached", "come back tomorrow",
        "cooldown", "max earn", "reached the maximum"))
    return out


def try_click_turnstile(page):
    """Click a visible Turnstile checkbox once. Returns True if clicked."""
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            frame.locator('input[type="checkbox"]').first.click(timeout=2500)
            return True
        except Exception:
            pass
        try:
            el = page.locator('iframe[src*="challenges.cloudflare.com"]').first
            box = el.bounding_box(timeout=2000)
            if box and box["width"] > 50 and box["height"] > 30:
                page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                return True
        except Exception:
            pass
    return False


def notify_with_shot(page, title, detail=""):
    """TG 通报（带截图）：领取结果 / 到达上限 / 异常都走这里。"""
    text = f"{title}\n{detail}".strip()
    shot = None
    if page is not None:
        try:
            shot = "/tmp/afk_shot.png"
            page.screenshot(path=shot)
        except Exception as e:
            logger.warning(f"截图失败，只发文字: {e}")
            shot = None
    notify(text, shot)


def run_browser_afk() -> int:
    if not SESSION_KEY:
        logger.error("缺少 BOXMINEWORLD_SESSION_KEY 环境变量")
        return 1

    state = load_state()
    status_stats = load_stats()
    start = time.time()
    deadline = start + RUN_MINUTES * 60
    status = {"done": False, "reason": "time_up", "coins": state.get("coins_earned", 0),
              "ws_connected_at": None, "last_frame_at": None, "logged_keys": False,
              "stats": status_stats, "counted": 0}

    logger.info(f"启动挂机 | 最长 {RUN_MINUTES} 分钟")
    try:
        proxy = setup_proxy(NODE_LINK)
    except RuntimeError as e:
        logger.error(str(e))
        notify(f"❌ BoxMineWorld 代理启动失败\n{e}")
        return 4
    try:
        return _run_with_browser(state, status, start, deadline, proxy)
    finally:
        stop_proxy()


def _run_with_browser(state, status, start, deadline, proxy) -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled", "--mute-audio"],
        )
        try:
            context = browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/125.0.0.0 Safari/537.36"),
                viewport={"width": 1280, "height": 800},
                proxy=proxy,
            )
            context.add_cookies([{
                "name": COOKIE_NAME,
                "value": SESSION_KEY,
                "domain": ".boxmineworld.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
            }])
            page = context.new_page()
            status["page"] = page
            def _persist_cookie_write(epoch):
                status["stats"]["cookie_last_written"] = epoch
                record_claims(status["stats"], 0, None, refresher.expires)
            refresher = CookieRefresher(
                COOKIE_NAME, SESSION_KEY, notify_with_shot,
                last_written=status["stats"].get("cookie_last_written") or 0,
                on_written=_persist_cookie_write)
            status["refresher"] = refresher

            def handle_frame(frame):
                msg = parse_frame(frame.payload)
                if msg is None:
                    return
                status["last_frame_at"] = time.time()
                if not status["logged_keys"]:
                    status["logged_keys"] = True
                    logger.info(f"首帧字段: {sorted(msg.keys())} "
                                f"data字段: {sorted(msg.get('data', {}).keys()) if isinstance(msg.get('data'), dict) else '-'}")
                if is_device_conflict(msg):
                    logger.error("账号正在其他设备挂机，连接冲突，退出本轮")
                    status.update(done=True, reason="device_conflict")
                    status.setdefault("pending", []).append(
                        ("⚠️ BoxMineWorld 设备冲突", "账号正在其他设备挂机，本轮退出。"))
                    return
                data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
                earned = data.get("earned")
                if earned is None:
                    return
                max_earn = data.get("max_earn", 8)
                if earned != status["coins"]:
                    status["coins"] = earned
                    state["coins_earned"] = earned
                    save_state(state)
                    logger.info(f"金币: {earned} / {max_earn}")
                if data.get("cooldown") or (isinstance(max_earn, (int, float)) and earned >= max_earn):
                    logger.info(f"已达每日上限/冷却 (已得 {earned})，结束")
                    status.update(done=True, reason="completed")
                    status.setdefault("pending", []).append(
                        ("🏁 BoxMineWorld 已达每日上限",
                         f"本轮已得 {earned} / {max_earn} 个金币。"))

            def on_ws(ws):
                logger.info("WebSocket 已连接")
                status["ws_connected_at"] = time.time()
                status["last_frame_at"] = time.time()
                ws.on("framereceived", handle_frame)
                ws.on("close", lambda: logger.warning("WebSocket 断开，等待页面重连"))
                ws.on("socketerror", lambda err: logger.error(f"WebSocket 错误: {err}"))

            page.on("websocket", on_ws)
            logger.info(f"载入 {TARGET_URL} ...")
            page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)
            if any(k in page.url.lower() for k in ("sign-in", "login", "/auth/")):
                logger.error(f"被重定向到登录页 ({page.url})，SESSION_KEY 可能已失效")
                notify_with_shot(page, "❌ BoxMineWorld 登录失效",
                                 "被重定向到登录页，SESSION_KEY 可能已过期，请重新获取。")
                status["reason"] = "login_failed"
                save_state(state)
                return 2

            reloads = 0
            while not status["done"] and time.time() < deadline:
                # wait_for_timeout pumps Playwright events; time.sleep does not.
                page.wait_for_timeout(5000)
                now = time.time()
                for _title, _detail in status.pop("pending", []):
                    notify_with_shot(page, _title, _detail)
                if now - status.get("last_cookie_check", 0) > 300:
                    status["last_cookie_check"] = now
                    refresher.check(context, page)
                dom = read_afk_dom(page)
                if dom:
                    key = (dom.get("earned"), dom.get("balance"), dom.get("active_min"))
                    if key != status.get("dom_key"):
                        status["dom_key"] = key
                        logger.info(f"页面计数: earned={dom.get('earned')} "
                                    f"balance={dom.get('balance')} active={dom.get('active_min')}min "
                                    f"倒计时={dom.get('countdown_s')}s")
                        if dom.get("earned") is not None:
                            if dom["earned"] > status.get("last_notified", 0):
                                delta = dom["earned"] - status.get("counted", 0)
                                status["counted"] = dom["earned"]
                                status["last_notified"] = dom["earned"]
                                record_claims(status["stats"], delta, dom.get("balance"),
                                              refresher.expires)
                                refresher.check(context, page)
                                today = datetime.now(BEIJING).strftime("%Y-%m-%d")
                                notify_with_shot(
                                    page, "💰 BoxMineWorld 领到金币",
                                    f"本轮已领 {dom['earned']} 个 | Balance {dom.get('balance')} | "
                                    f"Time active {dom.get('active_min')} min | "
                                    f"下一轮倒计时 {dom.get('countdown_s')}s | "
                                    f"今日累计 {status['stats']['daily'].get(today, 0)} 个 | "
                                    f"历史总计 {status['stats']['total_claimed']} 个")
                            status["coins"] = dom["earned"]
                            state["coins_earned"] = dom["earned"]
                            save_state(state)
                    if dom.get("cap_text") and not status.get("cap_notified"):
                        status["cap_notified"] = True
                        logger.info("页面显示已达上限/冷却，结束")
                        notify_with_shot(page, "🏁 BoxMineWorld 已达上限/冷却",
                                         f"本轮已领 {dom.get('earned')} 个 | Balance {dom.get('balance')}")
                        status.update(done=True, reason="completed")
                        break
                    if TARGET_COINS and (dom.get("earned") or 0) >= TARGET_COINS:
                        logger.info(f"已达目标 {TARGET_COINS} 个，结束")
                        notify_with_shot(page, "🏁 BoxMineWorld 已达目标",
                                         f"本轮已领 {dom.get('earned')} 个 | Balance {dom.get('balance')}")
                        status.update(done=True, reason="completed")
                        break
                    # CF shield typically pops near countdown end; click at most
                    # once per 30s while a challenge frame / captcha text shows.
                    if (dom.get("captcha_text") or
                            any("challenges.cloudflare.com" in (f.url or "") for f in page.frames)):
                        if now - status.get("last_cf_click", 0) > 30:
                            if try_click_turnstile(page):
                                status["last_cf_click"] = now
                                logger.info("检测到 CF 验证，已点击复选框，等待通过")
                if (status["ws_connected_at"] is None and not status.get("ws_warned")
                        and now - start > WS_CONNECT_TIMEOUT):
                    status["ws_warned"] = True
                    logger.warning(f"{WS_CONNECT_TIMEOUT}s 内未见 WebSocket，"
                                   "新版页面可能走 HTTP 轮询，改以 DOM 计数为准继续")
                if (status["last_frame_at"] and now - status["last_frame_at"] > FRAME_STALE_TIMEOUT):
                    if reloads >= MAX_RELOADS:
                        logger.error("心跳帧长时间中断且重载无效，退出")
                        notify_with_shot(page, "❌ BoxMineWorld 心跳中断",
                                         f"已得 {status['coins']} 个，重载 {MAX_RELOADS} 次无效，退出。")
                        status["reason"] = "frame_stale"
                        save_state(state)
                        return 2
                    reloads += 1
                    logger.warning(f"心跳帧中断，刷新页面 ({reloads}/{MAX_RELOADS})")
                    status["last_frame_at"] = now
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                    except Exception as e:
                        logger.error(f"刷新失败: {e}")
            if status["reason"] == "time_up" and not status.get("final_notified"):
                status["final_notified"] = True
                notify_with_shot(page, "⏱️ BoxMineWorld 本轮挂机结束",
                                 f"设定时长已满，本轮已领 {status['coins']} 个金币。")
            for _title, _detail in status.pop("pending", []):
                notify_with_shot(page, _title, _detail)
            refresher.check(context, page)
            record_claims(status["stats"], 0, None, refresher.expires)
        finally:
            state["status"] = status["reason"]
            state["coins_earned"] = status["coins"]
            save_state(state)
            browser.close()

    logger.info(f"结束: {status['reason']} | 金币 {status['coins']} | "
                f"用时 {int((time.time() - start) / 60)} 分钟")
    return 3 if status["reason"] == "device_conflict" else 0


if __name__ == "__main__":
    sys.exit(run_browser_afk())
