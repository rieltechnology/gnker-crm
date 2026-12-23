# GNKER 工作台设计规范（2026-12-23）

身份：深海军蓝（logo navy `#0a2138`）+ 青绿强调 `#0f766e`，克制留白，
对标 Intercom/Linear 的克制，不复制任何一家。深色侧栏 + 浅色内容区：
侧栏是品牌锚点，内容区长时间阅读不累；激活态青绿渐变。

## Tokens（style.css `:root`，唯一来源）
- 色：`--bg #eef1f5` / `--surface #fff` / `--surface-muted #f6f8fa` /
  `--border #e2e8f0` / `--text #16222e` / `--text-2 #475569` / `--muted #7c8a9a`
  `--navy #0a2138` / `--primary #0d3a5c` / `--accent #0f766e`（hover `#115e59`，
  soft `#e6f4f1`）/ success/warn/danger 及 soft、hover/active/disabled 态。
- 字阶：12/13/14/16/20/24，权重 400/600/700/800，数字 tabular-nums。
- 间距：4pt 网格 `--sp-1..8`。圆角：8/10/14/18/full。
- 阴影：sm（卡片）/ 默认 / lg（弹窗、toast、登录）。
- 动效：`--motion 160ms cubic-bezier(.2,.7,.3,1)`；尊重
  `prefers-reduced-motion`。焦点环 `--focus-ring` 青绿 3px。

## 组件
按钮 primary（青绿）/secondary/ghost/danger/dark，sm/默认两档；
输入框统一边框+焦点环，文件选择按钮本地化样式；
卡片 14px 圆角+sm 阴影；表格表头 12px 大写字距、行 hover；
徽章/状态丸 full 圆角带语义色；tabs 胶囊、激活海军蓝；
分页、弹窗/抽屉 lg 阴影、toast 海军蓝、空状态圆环图标、
骨架屏 `.skeleton`、头像海军蓝→青绿渐变、侧栏/顶栏（毛玻璃）、
console 三栏、聊天气泡（对方白/己方青绿 soft/自动虚线框）、KPI 卡。
图标：一套 inline SVG 线条图标（导航/底栏），按钮不再用 emoji；
状态点保留。表情选择器本身保留 emoji（那是内容不是图标）。

## 规则
新页面只用 token，不写死颜色/圆角；密度以留白分层级，
一屏先看清标题、主数字、主按钮。手机触控 ≥44px，底栏 SVG。
