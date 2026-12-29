"""NODE_LINK proxy setup, adapted from the user's HidenCloud renewal script.

Supports vless/vmess/trojan/hysteria2/anytls/tuic via a local sing-box
(mixed inbound 127.0.0.1:10808), and socks5/http links directly.
If NODE_LINK is set but the proxy cannot be brought up, raise instead of
silently falling back to a direct connection (unless ALLOW_DIRECT_FALLBACK).
Credentials are never logged.
"""
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.parse
import urllib.request

logger = logging.getLogger("BoxMineWorld-AFK")
LOCAL_PROXY = "http://127.0.0.1:10808"
_proc = None


def _b64_decode(s):
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", errors="ignore")


def _build_tls(params, default_sni):
    security = params.get("security", [""])[0].lower()
    sni = params.get("sni", params.get("peer", [default_sni]))[0] or default_sni
    insecure = params.get("insecure", params.get("allowInsecure", ["0"]))[0] in ("1", "true", "True")
    tls = {"enabled": True, "server_name": sni, "insecure": insecure}
    alpn = params.get("alpn", [""])[0]
    if alpn:
        tls["alpn"] = [x.strip() for x in urllib.parse.unquote(alpn).split(",") if x.strip()]
    fp = params.get("fp", [""])[0]
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    if security == "reality":
        pbk = params.get("pbk", [""])[0]
        if not pbk:
            raise ValueError("Reality 节点缺少 pbk 参数")
        tls["reality"] = {"enabled": True, "public_key": pbk,
                          "short_id": params.get("sid", [""])[0]}
        tls.setdefault("utls", {"enabled": True, "fingerprint": "chrome"})
    return tls


def _build_transport(net_type, params, host_default=""):
    net = (net_type or "tcp").lower()
    path = urllib.parse.unquote(params.get("path", ["/"])[0] or "/")
    host = params.get("host", [host_default])[0] or host_default
    if net in ("ws", "websocket"):
        t = {"type": "ws", "path": path.split("?")[0]}
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":
        return {"type": "grpc",
                "service_name": params.get("serviceName", params.get("path", [""]))[0]}
    if net in ("http", "h2"):
        t = {"type": "http", "path": path}
        if host:
            t["host"] = [host]
        return t
    if net == "httpupgrade":
        t = {"type": "httpupgrade", "path": path}
        if host:
            t["host"] = host
        return t
    return None


def parse_node_link_to_outbound(link):
    link = link.strip()
    if link.startswith("vmess://"):
        data = json.loads(_b64_decode(link[8:]))
        server, port = data.get("add", ""), int(data.get("port", 443))
        sni = data.get("sni") or data.get("host") or server
        out = {"type": "vmess", "tag": "proxy", "server": server, "server_port": port,
               "uuid": data.get("id", ""), "alter_id": int(data.get("aid", 0)),
               "security": data.get("scy", "auto") or "auto"}
        if data.get("tls") == "tls":
            out["tls"] = {"enabled": True, "server_name": sni,
                          "insecure": data.get("verify_cert") is False}
            if data.get("fp"):
                out["tls"]["utls"] = {"enabled": True, "fingerprint": data["fp"]}
        params = {"path": [data.get("path", "/")], "host": [data.get("host", "")],
                  "serviceName": [data.get("path", "")]}
        trans = _build_transport(data.get("net", "tcp"), params, sni)
        if trans:
            out["transport"] = trans
        return out

    parsed = urllib.parse.urlsplit(link)
    scheme = parsed.scheme.lower()
    user = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    server, port = parsed.hostname or "", parsed.port or 443
    params = urllib.parse.parse_qs(parsed.query)
    pwd = f"{user}:{password}" if password else user

    if scheme == "vless":
        out = {"type": "vless", "tag": "proxy", "server": server,
               "server_port": port, "uuid": user}
        if params.get("flow", [""])[0]:
            out["flow"] = params["flow"][0]
        if params.get("security", ["none"])[0].lower() in ("tls", "reality"):
            out["tls"] = _build_tls(params, server)
    elif scheme == "trojan":
        out = {"type": "trojan", "tag": "proxy", "server": server, "server_port": port,
               "password": user, "tls": _build_tls(params, server)}
    elif scheme in ("hysteria2", "hy2"):
        out = {"type": "hysteria2", "tag": "proxy", "server": server, "server_port": port,
               "password": pwd, "tls": _build_tls(params, server)}
        obfs = params.get("obfs", [""])[0]
        if obfs and obfs != "none":
            out["obfs"] = {"type": obfs, "password": params.get("obfs-password", [""])[0]}
        return out
    elif scheme == "anytls":
        return {"type": "anytls", "tag": "proxy", "server": server, "server_port": port,
                "password": pwd, "tls": _build_tls(params, server)}
    elif scheme == "tuic":
        return {"type": "tuic", "tag": "proxy", "server": server, "server_port": port,
                "uuid": user, "password": password,
                "congestion_control": params.get("congestion_control", ["bbr"])[0],
                "udp_relay_mode": params.get("udp_relay_mode", ["native"])[0],
                "tls": _build_tls(params, server)}
    elif scheme in ("ss", "shadowsocks"):
        method, _, ss_pwd = user.partition(":")
        if not ss_pwd:  # ss://base64(method:password)@host:port
            method, _, ss_pwd = _b64_decode(user).partition(":")
        return {"type": "shadowsocks", "tag": "proxy", "server": server,
                "server_port": port, "method": method, "password": ss_pwd}
    else:
        raise ValueError(f"不支持的 NODE_LINK 协议头: {scheme}://")

    trans = _build_transport(params.get("type", ["tcp"])[0], params, server)
    if trans:
        out["transport"] = trans
    return out


def _version_ok(path):
    try:
        out = subprocess.run([path, "version"], capture_output=True, text=True, timeout=10)
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", out.stdout or "")
        return (int(m.group(1)), int(m.group(2))) >= (1, 12) if m else True
    except Exception:
        return True


def _ensure_singbox():
    if os.path.isfile("./sing-box") and os.access("./sing-box", os.X_OK) and _version_ok("./sing-box"):
        return "./sing-box"
    found = shutil.which("sing-box")
    if found and _version_ok(found):
        return found
    ver = "1.12.0"
    url = f"https://github.com/SagerNet/sing-box/releases/download/v{ver}/sing-box-{ver}-linux-amd64.tar.gz"
    logger.info("下载 sing-box v%s ...", ver)
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, open("sb.tar.gz", "wb") as f:
                shutil.copyfileobj(resp, f, 1024 * 256)
            break
        except Exception as e:
            last = e
            logger.warning("sing-box 下载第 %d/3 次失败: %s", attempt + 1, e)
            if os.path.exists("sb.tar.gz"):
                os.remove("sb.tar.gz")
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"sing-box 下载 3 次都失败: {last}")
    try:
        with tarfile.open("sb.tar.gz", "r:gz") as tar:
            for member in tar.getmembers():
                if member.name.endswith("/sing-box"):
                    member.name = "sing-box"
                    tar.extract(member, ".", filter="data")
                    break
            else:
                raise RuntimeError("压缩包里没有 sing-box")
    finally:
        if os.path.exists("sb.tar.gz"):
            os.remove("sb.tar.gz")
    os.chmod("./sing-box", 0o755)
    return "./sing-box"


def _exit_ip(proxy_url):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    req = urllib.request.Request("https://api.ip.sb/ip", headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=10) as resp:
        return resp.read().decode().strip()


def setup_proxy(node_link):
    """Return Playwright proxy dict or None. Raise if NODE_LINK set but unusable."""
    global _proc
    if not node_link:
        return None
    link = node_link.strip().splitlines()[0].strip()
    allow_direct = os.getenv("ALLOW_DIRECT_FALLBACK", "false").lower() == "true"
    try:
        if link.startswith(("socks5://", "socks5h://", "http://", "https://")):
            parsed = urllib.parse.urlsplit(link)
            proxy = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
            if parsed.username:
                proxy["username"] = urllib.parse.unquote(parsed.username)
            if parsed.password:
                proxy["password"] = urllib.parse.unquote(parsed.password)
            logger.info("NODE_LINK 直连代理 %s 出口 IP: %s", proxy["server"], _exit_ip(link))
            return proxy

        logger.info("解析 NODE_LINK (%s://)，启动本地 sing-box ...", link.split("://")[0])
        config = {"log": {"level": "warn"},
                  "inbounds": [{"type": "mixed", "tag": "mixed-in",
                                "listen": "127.0.0.1", "listen_port": 10808}],
                  "outbounds": [parse_node_link_to_outbound(link)]}
        cfg_path = "/tmp/sb_local.json"  # contains node credentials; keep out of repo
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        sb = _ensure_singbox()
        chk = subprocess.run([sb, "check", "-c", cfg_path],
                             capture_output=True, text=True, timeout=30)
        if chk.returncode != 0:
            raise RuntimeError(f"sing-box 配置校验失败: {(chk.stderr or chk.stdout)[:300]}")
        _proc = subprocess.Popen([sb, "run", "-c", cfg_path],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        ip = None
        for _ in range(15):
            time.sleep(1)
            if _proc.poll() is not None:
                break
            try:
                ip = _exit_ip(LOCAL_PROXY)
                if ip:
                    break
            except Exception:
                continue
        if _proc.poll() is not None:
            err = _proc.stderr.read().decode("utf-8", "ignore")[:300]
            raise RuntimeError(f"sing-box 启动退出: {err}")
        if not ip:
            raise RuntimeError("sing-box 已启动但 15 秒内代理不出网")
        logger.info("sing-box 代理就绪，出口 IP: %s", ip)
        return {"server": LOCAL_PROXY}
    except Exception as e:
        stop_proxy()
        if allow_direct:
            logger.warning("NODE_LINK 代理失败 (%s)，按 ALLOW_DIRECT_FALLBACK 直连", e)
            return None
        raise RuntimeError(f"NODE_LINK 已配置但代理没起来，拒绝直连: {e}") from e


def stop_proxy():
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
        try:
            _proc.wait(timeout=5)
        except Exception:
            _proc.kill()
    _proc = None
    if os.path.exists("/tmp/sb_local.json"):
        os.remove("/tmp/sb_local.json")
