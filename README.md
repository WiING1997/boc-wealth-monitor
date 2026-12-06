# 中国银行新上理财产品云端订阅提醒 (BOC Wealth Monitor)

基于 **GitHub Actions 每小时定时巡检 + 微信消息实时推送** 的中国银行个人理财新品监控工具。无需本地电脑开机、无需服务器费用、零第三方 Python 依赖库，全天候自动运行。

---

## ✨ 核心特性

1. **官方双源全覆盖（自营 + 代销）**
   - **主数据源**：中国银行官方「投资理财产品查询平台」接口（`e.boc.cn`），一次覆盖 **中银理财（自营子公司）** 以及 **招银、兴银、工银、建信、汇华、广银、光大、交银、信银等全部 22 家合作代销理财公司** 的在售个人理财产品。
   - **辅助增强源**：中银理财官网新发募集接口（`bocwm.cn`），自动为中银理财认购期新品补全**官网详情页直达链接**，并兜底捕获刚挂网的新品。
2. **关键投资要素一目了然**
   - 推送卡片直接展示：**产品名称、自营/代销标签、业绩比较基准、风险等级（R1–R5）、起购金额与币种、封闭/开放期限（自动折算存续天数）、认购起止日期、产品代码**。
   - 同一产品的 A/B/C 多份额自动合并展示，避免刷屏。
3. **多微信推送通道即插即用**
   - 原生支持 **WxPusher（极简 SPT 免建应用模式 / 标准应用模式）**、**开源自建 wxpush（Cloudflare Workers 等）**、**PushPlus**、**Server酱（Turbo / Server酱³）**、**企业微信群机器人 Webhook**，配置任意一个即可（也可同时配置多个）。
4. **每小时准点播报（公募 + ≤30天）**
   - 默认筛选：**公募理财 + 锁定期/最短持有期 ≤ 30 天**。
   - **每小时必推一次**：若当小时有新上架产品，推送 **`📢 [发现新品]`** 提醒并自动更新 `data/seen_products.json`；若当小时无新增产品，仍会准点推送 **`⏰ [每小时播报]`** 汇总卡片（展示当前最新上架的前 8 款在售短期公募理财），让你随时掌握运行状态与最新可买产品。

---

## 🚀 三步快速上线指南

### 第一步：获取微信推送密钥（任选其一即可）

| 推送渠道 | 适用场景 | 获取步骤 | 需要填写的 GitHub Secret 名称 |
| :--- | :--- | :--- | :--- |
| **WxPusher 极简推送**（最省事） | 免创建应用，微信/App 直接收 Markdown 卡片 | 扫码获取以 `SPT_` 开头的极简推送令牌（[官方说明](https://wxpusher.zjiecode.com/docs/#/?id=spt)） | `WXPUSHER_SPT` |
| **WxPusher 标准模式** | 微信公众号服务号卡片推送（支持多人/主题） | 登录 [WxPusher 后台](https://wxpusher.zjiecode.com/admin/) 创建应用拿 `AT_xxx`，扫码关注拿 `UID_xxx` | `WXPUSHER_APP_TOKEN` 与 `WXPUSHER_UIDS` |
| **自建 wxpush**（Cloudflare Workers） | 已部署开源 `wxpush` 微信公众号模板推送 | 准备你的 Worker 地址（如 `https://xxx.workers.dev`）与 `API_TOKEN` | `WXPUSH_URL` 与 `WXPUSH_TOKEN` |
| **PushPlus** | 个人微信直接收公众号卡片 | 微信扫码登录 [pushplus.plus](https://www.pushplus.plus/) → 复制 **Token** | `PUSHPLUS_TOKEN` |
| **Server酱** | 个人微信服务号 / 企业微信应用 | 登录 [sct.ftqq.com](https://sct.ftqq.com/) → 复制 **SendKey** | `SERVERCHAN_SENDKEY` |
| **企业微信群机器人** | 个人微信绑定企业微信插件接收群通知 | 在企业微信群添加「群机器人」→ 复制 **Webhook 地址** | `WECOM_WEBHOOK_URL` |

---

### 第二步：上传代码到你的 GitHub 仓库

1. 登录 GitHub，点击右上角 **New repository** 创建一个新仓库（例如命名为 `boc-wealth-monitor`）。
   - 💡 **提示**：公开仓库（Public）可无限免费使用 GitHub Actions 定时任务；私有仓库（Private）每月有 2,000 分钟免费额度（本项目每次运行仅耗时约 8 秒，一个月 720 次总计仅消耗约 100 分钟，私有仓库也完全够用）。
2. 在本目录打开终端，推送代码到你的 GitHub 仓库：

```powershell
cd "d:\省立医院工作相关\My Antigravity\boc-wealth-monitor"
git init
git branch -M main
git add .
git commit -m "feat: 初始化中国银行新上理财产品监控订阅"
git remote add origin https://github.com/WiING1997/boc-wealth-monitor.git
git push -u origin main
```

---

### 第三步：配置 GitHub Secret 并一键测试

1. 打开你的 GitHub 仓库页面，依次点击：
   **`Settings`** → 左侧菜单 **`Secrets and variables`** → **`Actions`** → 点击绿色按钮 **`New repository secret`**。
2. 根据第一步选择的渠道添加密钥：
   - **Name**：填 `PUSHPLUS_TOKEN`（或 `SERVERCHAN_SENDKEY` / `WECOM_WEBHOOK_URL`）
   - **Secret**：粘贴你复制的 Token / SendKey / Webhook URL，点击 **Add secret**。
3. **立即手动测试一次**：
   - 点击仓库顶部的 **`Actions`** 标签页（若提示启用 Workflows 请点击绿色按钮启用）。
   - 在左侧点击 **「中国银行新上理财产品订阅提醒」** → 点击右侧 **`Run workflow`** → 直接点击绿色的 **`Run workflow`**。
   - 等待约 **10 秒**，你的微信就会收到第一条 **「🎉 中行理财新品订阅已启动（附最新上架 8 款预览）」** 消息！此后系统将在**每小时第 8 分钟**全自动后台巡检。

---

## ⚙️ 可选进阶筛选（无需改代码）

默认监控 **全部新发售个人理财产品（含中银理财自营及全部代销机构）**。如果你后续想缩小提醒范围，只需在 GitHub 仓库的 **`Settings` → `Secrets and variables` → `Actions` → `Variables` 标签页** 点击 **`New repository variable`** 添加以下任意变量即可生效：

| 变量名 (`Name`) | 示例值 (`Value`) | 作用说明 |
| :--- | :--- | :--- |
| `ALWAYS_PUSH_HOURLY` | `true`（当前默认） | 每小时无论有无新品均发送推送；若想改为仅上新时推送可设为 `false` |
| `MAX_LOCKUP_DAYS` | `30`（当前默认） | 最大锁定期/最短持有期天数上限（默认已设为 `30` 天；填 `0` 则不限期限） |
| `ONLY_CNY` | `true` | 仅提醒 **人民币（CNY）** 理财产品，过滤美元/英镑等外币产品 |
| `ONLY_PUBLIC` | `true`（当前默认） | 仅提醒 **公募** 理财产品，过滤私募/合格投资者专享产品（填 `false` 可放开） |
| `ONLY_BOC_SELF` | `true` | 仅提醒 **中银理财** 自营产品，过滤其他代销机构产品 |
| `MAX_RISK_LEVEL` | `R2` | 仅提醒不超过指定风险等级的产品（可选 `R1`、`R2`、`R3`、`R4`） |
| `KEYWORDS_INCLUDE` | `稳富,惠享` | 仅提醒名称或机构包含任一关键词的产品（英文逗号分隔） |
| `KEYWORDS_EXCLUDE` | `养老,私银` | 排除名称包含指定关键词的产品（英文逗号分隔） |

---

## 💻 本地调试命令（可选）

```powershell
# 仅抓取真实数据并在终端打印微信卡片预览（不发微信、不改状态文件）
py -3 src/monitor.py --dry-run

# 本地携带 Token 实测发送一次微信推送
$env:PUSHPLUS_TOKEN="你的Token"
py -3 src/monitor.py --force-test-push
```
