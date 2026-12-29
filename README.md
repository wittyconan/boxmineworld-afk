# BoxMineWorld AFK（极简核心版）

只保留核心：注入 Cookie 打开 `boxmineworld.com/afk/` 挂机保活，
每轮倒计时最后一分钟监控 CF 盾并自动点击通过。
无计数、无统计、无 TG、无 Cookie 自动写回（Cookie 约 7 天过期，手动更新 Secret）。

Secrets 只需两个：
- `BOXMINEWORLD_SESSION_KEY`：整段 `完整Cookie名字=完整值`
- `NODE_LINK`：节点链接（sing-box 代理出口，可选，不填直连）

Actions 手动触发，`run_minutes` 默认 60。每日定时已停用。
