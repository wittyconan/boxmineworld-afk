# BoxMineWorld AFK 自动挂机

GitHub Actions 每日自动挂 [boxmineworld.com/afk](https://boxmineworld.com/afk/)，
领满每日上限（8 点）后立即退出。无需服务器，不用盯。

## 怎么跑

- **定时**：每天 UTC 23:05（德国零点后 5 分钟，北京时间 07:05；夏令时德国 01:05）
  自动触发；另有 UTC 23:37 备份触发，防 GitHub 丢弃单次定时。
  若当天已领满，备份触发会直接退出，不重复通知、不覆盖记录。
- **手动**：Actions → BoxMineWorld AFK Earn → Run workflow（无参数）。
- **流程**：`NODE_LINK` 节点起本地 sing-box 代理 → Firefox 引擎
  （invisible-playwright）邮箱密码登录，Turnstile 自动通过 →
  平时按倒计时长睡，最后一轮倒计时最后 35 秒紧盯 CF 盾 →
  出现 Limit reached 立即截图（仅 Limit + Earned 卡片局部）发 TG 并退出。
- 单次运行上限 355 分钟；同一时间只跑一个（concurrency 排队不取消）。

## 每日记录

每次运行结束自动把 `last-run.txt` 提交回仓库根目录，只保留最后一天：

```
开始时间 / 完成时间（北京时间）
运行时长
共计领取: X 点
状态: 已达每日上限（或失败原因）
```

Actions 运行记录自动清理，只保留最新 1 条。

## Secrets（仓库 Settings → Secrets and variables → Actions）

| Secret | 用途 |
|---|---|
| `BOXMINEWORLD_EMAIL` | BoxMineWorld 登录邮箱 |
| `BOXMINEWORLD_PASSWORD` | BoxMineWorld 登录密码 |
| `NODE_LINK` | 节点链接（vless/vmess/trojan/hy2/tuic/anytls/ss/socks5/http），sing-box 代理出口；代理起不来直接失败、不直连 |
| `TG_BOT_TOKEN` | Telegram Bot token（上限通知） |
| `TG_CHAT_ID` | Telegram 接收 chat id |

## 文件

- `earn_boxmineworld.py` — 主脚本（登录、挂机、上限识别、局部截图、每日记录）
- `node_link.py` — NODE_LINK 解析 + 本地 sing-box 代理
- `tg_notify.py` — Telegram 通知
- `.github/workflows/earn_boxmineworld.yml` — 定时/手动触发、引擎与 sing-box 缓存、记录提交、旧运行清理
- `last-run.txt` — 最后一天运行记录（自动更新，勿手改）

## 说明

- 每日上限 8 点，德国零点重置（2026-12-31 实测）；官方未公布上限数字。
- 官方 API 无 AFK 接口，AFK 只能走网页并偶尔过人机检查，本脚本即网页自动化。
- 依赖版本已 pin（patchright 仅用于装 Firefox 系统依赖）。
