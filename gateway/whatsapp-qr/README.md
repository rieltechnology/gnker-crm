# WhatsApp 扫码网关（Baileys，非官方协议）

独立小服务：用 [Baileys](https://github.com/WhiskeySockets/Baileys)
（WhiskeySockets，MIT，`baileys ^7.2.2`，ESM-only）模拟 WhatsApp Web
扫码登录，**只给一次性小号试用**。

与官方 WhatsApp Cloud API 通道**完全分隔**：独立进程、独立数据表
（`whatsapp_qr_conversations` / `whatsapp_qr_messages`）、独立页面
`/whatsapp-qr`。不碰官方会话、群发额度（$0）和自动化。**没有群发接口**，
只有单发文本。

## 红线

- 默认关：CRM 侧不启用，网关不会被调用；网关本身启动后也不会自动连接，
  必须由 CRM 管理员点「开始扫码」调 `POST /connect`。
- 公司主号 180 / 188 黑名单在 CRM 侧双重硬拦（启用填号 + 网关实绑号
  `me_phone`），网关只如实上报实绑号码。
- 非官方协议违反 WhatsApp 条款，有封号风险，只能用一次性小号。

## 接口

除 `GET /health` 外都要求请求头 `X-Gateway-Secret: <GATEWAY_SECRET>`；
未配置 secret 时全部拒绝（503）。

| 接口 | 说明 |
|---|---|
| `GET /status` | `{state: disconnected\|qr\|connecting\|connected, qr_png_data_url, me_phone, me_name}` |
| `POST /connect` | 开始扫码登录（幂等）；二维码经 `/status` 返回 PNG data URL |
| `POST /logout` | 断开并清空 auth state（下次扫码是全新登录） |
| `POST /send` | `{to, text}` 单发文本；未连接返回 409。无群发接口 |

入站消息与连接状态变化 POST 到 `CRM_WEBHOOK_URL`
（CRM 的 `/api/whatsapp-qr/events`），带同一 secret 头。
payload：`{type:"message", direction, me_phone, peer_phone, peer_name,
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
| `AUTH_DIR` | 默认 `/data/auth`（卷持久化扫码登录态） |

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
    mem_limit: 256m

volumes:
  whatsapp_qr_auth:
```

CRM app 侧 env：`WHATSAPP_QR_GATEWAY_URL=http://whatsapp-qr-gateway:8791`、
`WHATSAPP_QR_GATEWAY_SECRET=<与网关相同>`。未配置时 CRM 页面诚实显示
「网关未部署」，不报错。

资源占用估算：Node + Baileys 空闲约 80–150MB 内存、近零 CPU，
auth 卷几 MB 级。回滚 = 停容器（`docker compose stop
whatsapp-qr-gateway`）即断开扫码通道，官方通道不受任何影响；
删卷 `whatsapp_qr_auth` 即彻底清除扫码登录态。

完整部署步骤见
`~/workspace/gnker-deploy/gnker-crm/whatsapp-qr-gateway-deploy.md`。
