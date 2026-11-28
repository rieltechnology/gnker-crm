# GNKER 采集助手（Chrome 扩展，MV3）

在 Walmart、亚马逊、Lazada、OZON、Etsy、美客多、Coupang、Fruugo、Allegro、eMAG、eBay、Shopee、速卖通的商品页上一键把商品采到
gnker-crm 的货源采集列表；侧边栏里直接打开 CRM 的货源列表，在 1688 页面上找货源时
不用切标签页。

## 文件

- `manifest.json` — MV3 清单（无图标文件：仓库同步不能传二进制文件，Chrome 会用默认图标）。
- `content.js` — 商品页注入：在页面右下角加“采到 CRM”按钮；用 Open Graph / JSON-LD /
  通用选择器提取标题、价格、货币、图片、链接；SKU 尽量从链接里取（亚马逊 ASIN、沃尔玛
  商品号、eBay 物品号、速卖通商品号、Etsy 刊登号、美客多商品码、Coupang 商品号、Fruugo
  商品号、Allegro 报价号、eMAG 商品码），取不到时 CRM 自动生成。
- `background.js` — Service Worker：接 content script 的采集请求，用存好的 CRM 地址 +
  API 令牌 POST 到 CRM；右键菜单“采集此商品到 CRM”。
- `options.html` / `options.js` — 设置页：CRM 地址 + API 令牌；保存时向 Chrome 申请
  该 CRM 地址的访问权限，并用 `GET /api/collect/ping` 测试连接。
- `popup.html` / `popup.js` — 工具栏弹窗：采集当前页、打开 CRM 侧边栏、在新标签页打开 CRM。
- `sidepanel.html` / `sidepanel.js` — Chrome 侧边栏：iframe 显示 CRM 的货源列表
  （需先在浏览器里登录过一次 CRM，否则 iframe 里显示登录页，也能直接登录）。

## 安装（开发者模式加载，未上架 Chrome 应用店）

1. 在 CRM 的“采集插件”页下载 `gnker-collector.zip`，解压到一个固定文件夹（不要删）。
2. 打开 `chrome://extensions`，打开右上角“开发者模式”。
3. 点“加载已解压的扩展程序”，选解压出的文件夹。
4. 点工具栏插件图标 → 设置，填 CRM 地址（如 `https://crm.gnker.com`）和
   API 令牌（CRM 里“设置 → API 令牌”新建，创建时只显示一次），点“保存并测试连接”。

## 数据与隐私

- 插件只读商品页的标题、价格、图片和链接并发到你自己的 CRM；不收集其他浏览数据。
- CRM 地址和令牌只存在你自己的浏览器同步存储里；令牌在 CRM 里只存 SHA-256 哈希。
- 采集同一商品链接两次不会重复建记录，第二次返回已有的那条。

## 与 1688 官方插件的关系

1688 官方插件（v1.2.4）负责“以图搜图找货源”：截图找同款、右键图片搜同款、
1688 详情页供应商面板。它只允许 1688.com 连接，CRM 无法直接和它通信。
结合方式：CRM 货源详情页点“1688 以图搜图”跳到 1688 搜图页，在站内用官方插件
挑供应商，把链接贴回 CRM 候选货源，设为最优并填采购成本价。工作台里嵌不了
真浏览器（1688 禁 iframe 嵌入，插件也只能装在电脑的 Chrome 里），所以用
“采集插件 + 侧边栏 CRM”这个组合代替。
