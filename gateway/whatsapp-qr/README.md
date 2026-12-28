# WhatsApp 扫码网关（Baileys，非官方协议）

独立小服务：用 [Baileys](https://github.com/WhiskeySockets/Baileys)
（WhiskeySockets，MIT，`baileys ^7.2.2`，ESM-only）模拟 WhatsApp Web
扫码登录，**只给一次性小号试用**。

与官方 WhatsApp Cloud API 通道**完全分隔**：独立进程、独立数据表
（`whatsapp_qr_accounts` / `whatsapp_qr_conversations` /
`whatsapp_qr_messages`）、独立页面 `/whatsapp-qr`。不碰官方会话、
群发额度（$0）和自动化。**没有群发接口**，只有单发文本。

## 多小号架构（2026-12-28）

**单进程多会话**，不是每号一个容器：小号在 CRM 页面动态添加，容器
无法随 UI 动态编排；内存也共享。每个小号一个 Baileys socket +
独立 auth 目录 `AUTH_DIR/<account_id>`，会话 Map 按 account_id 隔离，
入站 webhook 带 `account_id`。旧单号 auth（`AUTH_DIR` 根目录文件）
由第一个连接的小号自动认领移入其目录，已扫码登录不丢。

内存预算：Node+Baileys 基础约 60–80MB，每会话约 +25–45MB；
`MAX_SESSIONS` 默认 10（与 CRM 小号上限一致），5 号约 200–300MB，
建议 `mem_limit: 512m`（原单号 256m）。单进程崩溃会影响全部小号
会话（auth 在卷上，重启后逐号点连接/自动重连恢复），这是换取
动态加号与内存共享的取舍。

## 红线

- 默认关：CRM 侧不启用，网关不会被调用；网关本身启动后也不会自动连接，
  必须由 CRM 管理员点「开始扫码」调 `POST /connect`。
- 公司主号 180 / 188 黑名单在 CRM 侧**每号**双重硬拦（添加填号 +
  网关实绑号 `me_phone`，实绑与登记号码不一致也拒），网关只如实
  上报实绑号码；被拦只断该号会话、停用该号，其他小号不受影响。
- 非官方协议违反 WhatsApp 条款，有封号风险，只能用一次性小号。

## 接口

除 `GET /health` 外都要求请求头 `X-Gateway-Secret: <GATEWAY_SECRET>`；
未配置 secret 时全部拒绝（503）。

| 接口 | 说明 |
|---|---|
| `GET /status?account_id=N` | 该号 `{account_id, state, qr_png_data_url, me_phone, me_name}` |
| `GET /statuses` | 全部会话 `{sessions: {N: {...}}}`，页面一页多手机框一次取齐 |
| `POST /connect` | `{account_id}` 开始该号扫码登录（幂等）；超 `MAX_SESSIONS` 返回 429 |
| `POST /logout` | `{account_id}` 断开并清空该号 auth（其他号不受影响） |
| `POST /send` | `{account_id, to, text}` 单发文本；未连接返回 409。无群发接口 |

不带 `account_id` 的调用走 legacy default 会话（auth 在 `AUTH_DIR`
根目录），仅作向后兼容；CRM 始终带 account_id。account_id 只接受
纯数字，防路径穿越。

入站消息与连接状态变化 POST 到 `CRM_WEBHOOK_URL`
（CRM 的 `/api/whatsapp-qr/events`），带同一 secret 头。
payload：`{account_id, type:"message", direction, me_phone, peer_phone, peer_name,
text, provider_id, timestamp}` 或
`{type:"connection", state, me_phone, me_name}`。
只转发 1:1 文本消息，群聊/状态广播直接忽略。

重连：断线指数退避 2s→60s 上限；`loggedOut`（401，手机端退出/会话失效）
清 auth 并停在 disconnected，不自动重连。浏览器标识为正常桌面
Chrome（`Browsers.windows('Chrome')`），不伪装官方客户端。

## 环境变量

| 变量 | 说明 |
|---|---|
| `GATEWAY_SECRET` | 与 CRM `WHATSAPP_QR_GATEWAY_SECRET` 相同的一串随机密钥 |
| `CRM_WEBHOOK_URL` | 如 `http://app:8000/api/whatsapp-qr/events`（内网） |
| `PORT` | 默认 8791 |
| `AUTH_DIR` | 默认 `/data/auth`（卷持久化；每号子目录 `<account_id>`） |
| `MAX_SESSIONS` | 默认 10，同时连接的小号会话上限（内存预算） |

## 部署（docker-compose 片段）

**不要把网关端口公开到公网**：不写 `ports:`，只在 compose 内网里
被 CRM app 访问（`WHATSAPP_QR_GATEWAY_URL=http://whatsapp-qr-gateway:8791`）。

```yaml
  whatsapp-qr-gateway:
    build: ./gateway/whatsapp-qr
    container_name: gnker-whatsapp-qr-gateway
    environment:
      GATEWAY_SECRET: ${WHATSAPP_QR_GATEWAY_SECRET}
      CRM_WEBHOOK_URL: http://app:8000/api/whatsapp-qr/events
    volumes:
      - whatsapp_qr_auth:/data
    restart: unless-stopped
    mem_limit: 512m

volumes:
  whatsapp_qr_auth:
```

CRM app 侧 env：`WHATSAPP_QR_GATEWAY_URL=http://whatsapp-qr-gateway:8791`、
`WHATSAPP_QR_GATEWAY_SECRET=<与网关相同>`。未配置时 CRM 页面诚实显示
「网关未部署」，不报错。

资源占用估算：基础约 60–80MB + 每会话 25–45MB、近零 CPU，
auth 卷每号几 MB 级。回滚 = 停容器（`docker compose stop
whatsapp-qr-gateway`）即断开扫码通道，官方通道不受任何影响；
删卷 `whatsapp_qr_auth` 即彻底清除扫码登录态。

完整部署步骤见
`~/workspace/gnker-deploy/gnker-crm/whatsapp-qr-gateway-deploy.md`。
