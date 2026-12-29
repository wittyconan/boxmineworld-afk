# BoxMineWorld AFK Earn (fixed)

基于 argencat1900/boxmineworld 修复重写，适配新版 https://boxmineworld.com/afk/
（约 13 分 20 秒一个币，进度服务端保留）。

## Secrets（仓库 Settings → Secrets and variables → Actions）

| Secret | 必填 | 说明 |
|---|---|---|
| `BOXMINEWORLD_SESSION_KEY` | 是 | 登录 Cookie 整段 `名字=值`（新版名字形如 `__DONT_SHARE_BOXMINE_SE...`，在 DevTools → Application → Cookies 里复制整行名字和值拼起来；只填值则按旧名 `_SECURE_BOX_AUTH_SESSION_` 注入） |
| `NODE_LINK` | 否 | 节点链接 vless/vmess/trojan/hysteria2/anytls/tuic/ss/socks5/http；配了但代理起不来直接报错，不直连 |
| `TG_BOT_TOKEN` | 否 | Telegram Bot Token，领取/上限/异常通报用 |
| `TG_CHAT_ID` | 否 | 接收通报的 Chat ID |

## 运行

- 定时：每天 05:00 UTC（北京时间 13:00），默认挂 320 分钟
- 手动：Actions → BoxMineWorld AFK Earn → Run workflow，先用 60 分钟试跑
- 可选环境变量：`TARGET_COINS`（领够几个就停，0=挂满时长）、`ALLOW_DIRECT_FALLBACK=true`（代理失败允许直连）

## TG 通报（均带页面截图，截图失败自动降级纯文字）

- 💰 每领到一个金币：本轮已领 / Balance / Time active / 下一轮倒计时
- 🏁 到达每日上限/冷却/目标数
- ⚠️ 设备冲突（账号在其他设备挂机）
- ❌ 登录失效 / 心跳中断 / 代理启动失败
- ⏱️ 本轮时长挂满结束汇总
