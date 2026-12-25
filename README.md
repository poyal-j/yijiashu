# 一架书 · Yijiashu

面向个人 / 小型工作室的私人图书管理系统：**扫码入库 → ISBN 校验与查重 → DeepSeek 联网检索与来源核对 → 自动/人工完善资料 → 上架、借阅前管理、电子书与备份**。

本仓库当前为 **V1.2** 版本代码：在 V1.1 全部管理能力之上，新增「书架拍照整理」——书架大调整后按层拍照、裁剪、AI 识别书脊、人工校对（含重叠去重与中间插入）、缺失/待定位处理，并一次性应用位置更新（可撤销）。包含 FastAPI 后端、Vue 3 + TypeScript + Vite PWA 前端、Alembic 迁移、测试、部署/运维脚本与技术文档。

> 仓库**不包含**任何真实馆藏数据、数据库、封面上传、电子书文件、备份、真实 API Key、密码/Cookie 密钥或局域网证书。这些内容均由 `.gitignore` 排除；请使用自己的 `.env` 与数据目录运行。

## 功能概览（V1.2）

- **账号与权限**：成员登录 / 退出 / 改密；Argon2id 密码哈希、HttpOnly 会话 Cookie、登录限流、CSRF 校验与同源写保护。
- **书库**：关键词搜索（书名/作者/出版社/ISBN/分类/标签）、快捷筛选与进一步筛选、封面/列表视图、分册与套装标签、导出当前筛选。
- **书架与实体册**：书架与层管理（A–Z 书架构、每架 3–5 层）、层内排序与跨层移动、卖出/重新上架/未收藏、层书单抽屉、位置与状态追踪。
- **扫码入库**：EAN-13/ISBN 校验与查重、异步资料查询任务、DeepSeek 检索 + 服务端来源校验 + 结构化核对、进度轮询、人工复核/编辑、封面获取/手动上传、来源与冲突记录。
- **手动录入无 ISBN 图书**：不伪造 ISBN、不联网查询；可直接入库或存为未收藏；支持作者角色选择与封面。
- **分册独立书目（方案 B）**：同 ISBN 的多册书可拆为独立书目（共享 `set_id` 套装），每册独立题名、封面、电子书、状态与架位；支持扫码新增分册、拆分复本为分册、同 ISBN 目标分册选择与套装展示。
- **彻底删除**：整本删除（实体册、电子书、封面、查询记录、任务关联），需输入确认词；P0 冻结/查询中任务有保护；审计与扫码原始流水保留。
- **电子书**：PDF/EPUB 上传与 SHA-256 判重、状态管理、补全清单、PDF.js / EPUB.js 在线阅读（鉴权流、Range）。
- **导入导出**：Excel/CSV 模板、预览与错误行下载、分批提交；书目与实体册导出。
- **操作记录**：全量写操作审计、书目详情时间线、全局记录、按类别筛选与分页；详情含 ID 复用隔离。
- **备份与恢复**：每日自动备份、手动备份、下载、`--drill` 恢复演练与恢复（先停写，默认拒绝覆盖）。
- **PWA 与手机**：可安装 PWA、离线应用外壳（不含 `/api` 数据）、自动更新、局域网 HTTPS（自建本地 CA）、摄像头扫码、移动端底部抽屉/滚动优化。
- **发现与想买（V1.1）**：每月调研月报（默认每月 1 日 02:00 自动生成 + 发现页手动生成）、五类推荐（新版/作者新作/主题新书/丛书补全/电子版线索）、来源 URL 与馆藏/历史推荐/想买清单去重校验、无结果不编造、推荐「想买/忽略」反馈、想买清单（手动添加、备注、已购买、改回、移除）、AI 重点候选（候补池按重点图书的同作者/同丛书/同分类/同标签 + 关注方向确定性预筛，AI 只能从池中选 0–5 本；只提案，人工确认后才改星标）、自动月报失败自动重试（含首次最多 3 次、可调 1–5 次与间隔）与连续失败邮件通知（SMTP 可配、测试邮件按钮）、历史月报与失败/空结果/重试状态；详见 [`app/docs/V1.1-发现与想买-使用说明.md`](app/docs/V1.1-发现与想买-使用说明.md)。
- **AI 预算与独立 Key**：首次建库一次性预算用于资料查询；月度预算用于月度调研等后续任务；成本估算、用量记录与超预算暂停；图书工具使用**独立** DeepSeek API Key（界面配置或专用环境变量，不读取与 DSH 共用的 `DEEPSEEK_API_KEY`）。
- **P0 历史验证模块**：P0/A01 验证已归档，生产默认 `P0_VALIDATION_ENABLED=false` 关闭 `/api/p0/*`、P0 页面与入口；相关报告与样本数据不随仓库发布。
- **层位实拍照片（V1.1 批次二）**：点开层位可查看/上传/更换/移除本层实拍照片，与书脊示意、书单一起展示；支持 JPG/PNG/WebP，前端压缩 + 后端校验/去 EXIF；存 `data/covers/level-*`，随 covers 一起备份；登录后可读，上传/删除写审计。
- **离线扫码队列（V1.1 批次二）**：连续录入（含手动输入 ISBN）断网时先存本机 `localStorage` 队列，恢复网络后自动/手动按序同步；服务端按 `client_uuid` 幂等（重发不重复建书/加复本）；同步失败保留失败记录；有待同步记录时暂不允许封存本层。快速查重、新增图书确认与 P0 暂不离线。
- **已购想买转馆藏（V1.1 批次二）**：想买清单已购买条目可「转为馆藏」：有合法 ISBN 且馆藏已有同 ISBN → 关联已有书目，选择架位时追加一册复本；否则新建书目（写入 ISBN/作者/出版社/来源，不自动调用 AI）并可选入架/暂不入架；转换幂等，清单保留并标记已转馆藏。
- **期刊 / 杂志条码（977，V1.1 增补）**：支持 977 开头的 EAN-13 期刊/杂志条码（ISSN 条码）扫码、手动输入、查重、入库、导入与想买转馆藏；期刊入库为“待补充”，**不自动联网查询**（不建 AI 任务、不耗预算），请在详情页手动完善刊名/期号/封面；`978/979` 图书 ISBN 的原有校验与 AI 查询流程不变。
- **删除保护（V1.1 修复）**：启动 API 不再默认自动执行种子（`AUTO_SEED` 默认 `false`）；已有书架的库即使显式运行 seed 也不会补齐/重建用户删除的层或书架。
- **书架拍照整理（V1.2）**：用于书架跨层/跨架大调整后批量更新位置。建整理任务（全馆/按架/按层）→ 每层拍 1–3 张近景（可沿用现有层位实拍）并裁剪到目标层 → DeepSeek 视觉识别书脊 → 自动去重合并 → 人工校对（改选书目/具体复本、插入/删除、上下移、占位、缺失处理、暂不上架/已卖出）→ 对账通过后一次性应用（跨架/跨层迁移、原层压缩、可选更新层位实拍、全量快照可撤销）；任务期间锁定书库写操作，单任务费用软上限；新增复本状态「暂不上架（待定位）」可在详情页重新上架。详见 [`app/docs/V1.2-书架拍照整理-使用说明.md`](app/docs/V1.2-书架拍照整理-使用说明.md)。
- **V1.1 尚未包含**：云端正式部署与 PC 同步备份、月报导出/订阅推送、来源逐条抓取核验、邮件失败自动重发、期刊按 ISSN/刊名自动检索等（详见各 V1.1 使用说明“当前不包含”章节）。
- **V1.2 尚未包含**：自动裁剪建议框、占位直接新建书目、后台并发识别、两阶段检索优化、全馆全层真实基准与完整演练记录等（详见 V1.2 使用说明“当前未包含/限制”）。

## V1.2 书架拍照整理（已合并 main，当前局域网已启用）

- 业务调整后跨层/跨架大改书架：按目标层拍 1–3 张照片（密层建议 2 张近景、相邻重叠 2–3 本）→ 裁剪到目标层 → DeepSeek 视觉识别 → 自动去重 → 人工校对（改选/插入/删除/占位/缺失处理）→ 一次应用（跨架/跨层自动迁移、原层压缩、可选更新层位实拍、快照可撤销）。
- 功能开关 `REARRANGE_ENABLED` 代码默认 `false`；本项目局域网部署在 `app/backend/.env` 中设为 `true`（已通过真实场景测试后合并上线）；设为 `false` 即隐藏入口并禁用接口。
- 文档：[`app/docs/V1.2-书架拍照整理-开发方案.md`](app/docs/V1.2-书架拍照整理-开发方案.md)、[`V1.2-书架拍照整理-使用说明.md`](app/docs/V1.2-书架拍照整理-使用说明.md)、[`V1.2-开发进度与测试记录.md`](app/docs/V1.2-开发进度与测试记录.md)。

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.12、FastAPI、SQLAlchemy 2、SQLite（WAL）、Alembic、Pydantic v2、Argon2id、Pillow、httpx、pytest |
| 前端 | Vue 3、TypeScript、Vite 8、Vue Router、vite-plugin-pwa（Workbox）、PDF.js / EPUB.js |
| 部署 | Windows 本地运行（Uvicorn + 独立 worker）；局域网 HTTPS 由本地 CA + Node 反向代理提供；可选临时隧道 |
| 测试 | 后端 330 项 pytest（隔离临时 SQLite）；前端 `vue-tsc` + 构建检查 |

## 目录结构

```text
app/
├─ backend/                 # FastAPI 后端
│  ├─ app/                  # 业务代码（api / services / models / security / worker 等）
│  ├─ alembic/              # 数据库迁移
│  ├─ tests/                # pytest（隔离临时库，不使用真实数据）
│  ├─ scripts/              # 后端备份/恢复脚本
│  ├─ tools/                # 单次查询 CLI 等工具
│  ├─ requirements.txt
│  ├─ alembic.ini / pytest.ini
│  └─ .env.example          # 环境变量模板（不含真实密钥）
├─ frontend/                # Vue 3 + TS + Vite PWA
│  ├─ src/                  # 页面、组件、类型、API 封装
│  ├─ public/               # 图标与静态资源
│  ├─ scripts/              # PWA 图标生成
│  ├─ package.json / pnpm-lock.yaml / vite.config.ts / tsconfig.json
│  └─ .env.production       # 前端构建变量（VITE_P0_ENABLED=false）
├─ docs/                    # 公开技术文档（见下）
├─ scripts/                 # 启动、构建、备份、局域网 HTTPS、隧道脚本
└─ README.md                # 内部运维手册（含部署细节，不随公开仓库发布）
一架书-产品设计方案.md       # 产品设计方案（V1.0 功能、数据模型、验收口径）
```

## 快速开始（Windows 本地）

前置：Python 3.12、Node.js 24（使用 `corepack pnpm`），建议在项目根目录操作。

### 1) 后端

```powershell
cd app\backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# 编辑 .env：至少修改 SESSION_SECRET、SEED_MEMBER_PASSWORD；
# 设置 DeepSeek 独立 Key（YIJIASHU_DEEPSEEK_API_KEY，或启动后在界面配置）
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\python.exe -m app.seed
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

需要资料自动查询时，另开一个终端启动 worker：

```powershell
cd app\backend
.\.venv\Scripts\python.exe -m app.worker
```

> 也可使用 `app\scripts\run-api.ps1`（迁移 + 种子 + `--reload`）与 `run-worker.ps1`。  
> 首次登录使用 `.env` 中 `SEED_MEMBER_PASSWORD` 对应的初始密码；**请立即在「我的 → 账号安全」修改**。`DEV_SHOW_CREDENTIALS` 生产请保持 `false`。

### 2) 前端

```powershell
cd app\frontend
corepack pnpm install
corepack pnpm build      # 输出 dist/，由后端同源托管
```

开发模式（Vite 代理 `/api` 到 8000）：

```powershell
corepack pnpm dev --host 127.0.0.1
```

访问 `http://127.0.0.1:8000`（生产构建）或 Vite 开发地址；手机局域网访问与 HTTPS 见下。

### 3) 测试

```powershell
cd app\backend
.\.venv\Scripts\python.exe -m pytest tests -q
# 预期：330 passed（测试使用隔离临时 SQLite，不触碰 data/library.sqlite3）
```

前端检查：

```powershell
cd app\frontend
corepack pnpm run typecheck
corepack pnpm build
```

## 关键配置（`.env`）

| 变量 | 说明 |
|---|---|
| `APP_ENV` | `development` / `production`；生产默认不自动建表，需 Alembic 迁移 |
| `DATA_DIR` | 数据目录（SQLite、封面、电子书、备份）；默认 `./data`，**已被 git 忽略** |
| `SESSION_SECRET` | 会话签名密钥，务必替换为随机长串（`python -c "import secrets; print(secrets.token_urlsafe(48))"`） |
| `COOKIE_SECURE` | `auto` / `true` / `false`；HTTPS 下自动 `Secure` |
| `YIJIASHU_DEEPSEEK_API_KEY` | **图书工具专用** DeepSeek API Key；推荐在界面配置（数据库设置优先），不读取共享的 `DEEPSEEK_API_KEY` |
| `DEEPSEEK_MODEL` / `DEEPSEEK_BASE_URL` | 模型与接口地址（默认 `deepseek-flash` / `https://api.deepseek.com`） |
| `DEFAULT_FIRST_BUILD_BUDGET_CNY` / `DEFAULT_MONTHLY_BUDGET_CNY` | 首次建库预算（默认 100）/ 月度预算（默认 10），界面可调；超预算只暂停新的自动查询 |
| `SEED_MEMBER_PASSWORD` | 初始成员密码（仅开发/首次建库）；生产请设为强密码并尽快修改 |
| `DEV_SHOW_CREDENTIALS` | 登录页是否显示开发提示；**生产/公网访问必须 `false`** |
| `AUTO_SEED` | 启动 API 时是否自动执行种子；默认 `false`。首次安装请显式运行 `python -m app.seed`（或临时设 `true`）；**已有书架的库不会补齐/重建用户删除的书架或层** |
| `REARRANGE_ENABLED` | V1.2 书架拍照整理功能开关；**代码默认 `false`**（入口隐藏、接口禁用）。本项目局域网部署 `.env` 已设 `true`（测试通过后上线）；如需临时关闭改为 `false` 并重启 API |
| `P0_VALIDATION_ENABLED` | P0/A01 已归档，默认 `false` 关闭 P0 API、扫码模式与页面 |
| `BACKUP_ENABLED` / `BACKUP_HOUR` / `BACKUP_DIR` | 自动备份开关、北京时间小时、输出目录 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_TO` | 自动月报连续失败邮件通知；支持 SSL(465) / STARTTLS(587)；建议使用授权码；未配置时只记录“邮件未发送”。详见 V1.1 使用说明 |
| `RESEARCH_MAX_ATTEMPTS` / `RESEARCH_RETRY_DELAY_MINUTES` | 自动月报失败重试默认值（含首次 3 次、间隔 15 分钟；也可在 AI 设置界面调整） |
| `EBOOK_MAX_BYTES` / `IMPORT_MAX_BYTES` / `IMPORT_MAX_ROWS` | 电子书、导入文件与行数上限 |

完整变量与默认值见 [`app/backend/.env.example`](app/backend/.env.example)。

### AI API Key 独立配置

本工具与 DSH 等其它应用**不共用** API Key：

- 推荐：登录后进入 **我的 → AI 服务与用量 → 图书工具独立 API Key**，粘贴在 DeepSeek 控制台为图书工具单独创建的 Key，保存后下一个查询任务即生效（无需重启 worker）；界面只显示脱敏结果。
- 或使用专用环境变量 `YIJIASHU_DEEPSEEK_API_KEY`（改后需重启 API/worker）。优先级：界面配置 > 专用环境变量 > 未配置。
- 不再读取 `DEEPSEEK_API_KEY`；该变量可继续留给 DSH。明文 Key 不写入 API 响应、日志或审计。
- 历史用量与估算在「我的 → AI 服务与用量」查看；首次建库预算可调低以封顶。

## 手机访问与局域网 HTTPS

摄像头扫码要求安全上下文（HTTPS）。生产/验收推荐**局域网 HTTPS**（不依赖公网隧道）：

```powershell
# 1) 生成/更新本机 CA 与服务器证书（写入 app/backend/certs/，已被 git 忽略；自动识别局域网 IP）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File app\scripts\setup_lan_https.ps1
# 2) API 监听 0.0.0.0:8000（并启动 worker）
# 3) 启动 HTTPS 反向代理（0.0.0.0:8443 → 127.0.0.1:8000）
cd app
node scripts\lan-https-proxy.cjs
```

- 手机先打开 `http://<PC局域网IP>:8000/lan-https`（CA 安装引导页），下载并安装本地 CA 证书（Android：设置搜索“CA 证书/安装证书”→ CA 证书；iOS：Safari 安装描述文件并在“证书信任设置”完全信任）。
- 再打开 `https://<PC局域网IP>:8443`（建议 Chrome/系统浏览器；微信内置浏览器可能不信任用户 CA）。
- CA 有效期 10 年；PC 的局域网 IP 变化时重跑 `setup_lan_https.ps1`（默认复用 CA，手机无需重装）。证书、私钥、指纹文件均不随仓库发布。
- 备用 HTTP：`http://<PC局域网IP>:8000`（页面可用，但无摄像头扫码/PWA）；PC 本机用 `http://127.0.0.1:8000`。
- 临时公网隧道脚本在 `app/scripts/start-*.ps1`（可选；免费隧道不稳定，Cloudflare Quick 可能 429）；如使用公网访问请务必保持 `DEV_SHOW_CREDENTIALS=false` 并使用 HTTPS。

## 数据、密钥与安全

- **不提交**：`app/backend/.env*`（除 `.env.example`）、`app/backend/data/`（SQLite、封面、电子书、备份）、`app/backend/certs/`（CA/服务器私钥与证书）、`app/scripts/bin/`、日志、真实验收截图/报告、设计参考与旧副本。
- 备份 zip 与数据库包含全部馆藏数据和界面保存的 API Key（数据库设置表）；请像保护密码一样保护本机 `data/` 与备份文件，不要上传到公开位置。
- `.env` 中的 `SESSION_SECRET`、`SEED_MEMBER_PASSWORD` 与 `YIJIASHU_DEEPSEEK_API_KEY` 请使用自己的强随机值；不要在 issue/截图/日志中暴露。
- 建议仅在可信局域网内运行；如需公网暴露，请放在 HTTPS 反向代理后，开启 `COOKIE_SECURE=true`、关闭 `DEV_SHOW_CREDENTIALS`，并限制访问来源。
- 发现密钥泄露时：在 DeepSeek 控制台吊销/轮换 Key，在界面更新；修改 `.env` 中 `SESSION_SECRET` 使现有会话失效；更换成员密码。

## 文档

- 产品设计方案：[`一架书-产品设计方案.md`](一架书-产品设计方案.md)
- API 契约：[`app/docs/API-CONTRACT.md`](app/docs/API-CONTRACT.md)
- V1.0 补齐接口与页面契约：[`app/docs/V1.0-补齐-接口与页面契约.md`](app/docs/V1.0-补齐-接口与页面契约.md)
- 分册独立书目：[接口与页面契约](app/docs/分册独立书目-接口与页面契约.md)、[使用说明](app/docs/分册独立书目-使用说明.md)
- V1.1 发现与想买：[`app/docs/V1.1-发现与想买-使用说明.md`](app/docs/V1.1-发现与想买-使用说明.md)（月报、反馈、想买清单、重点候选候补池规则、自动重试与邮件通知、接口与数据表、当前边界）
- V1.1 批次二：[`app/docs/V1.1-层位照片-离线扫码-已购转馆藏-使用说明.md`](app/docs/V1.1-层位照片-离线扫码-已购转馆藏-使用说明.md)（层位照片、离线扫码队列、已购转馆藏规则/接口/边界）
- V1.1 期刊/杂志支持：[`app/docs/V1.1-期刊杂志条码支持说明.md`](app/docs/V1.1-期刊杂志条码支持说明.md)（977 条码规则、使用方式、不自动查询边界、接口与验证）
- 内部运维手册、验收清单、验收证据、P0 报告、备份演练记录、部署/交接材料保留在本机工作区，不随公开仓库发布（其中包含真实馆藏数据与部署信息）。

## 版本与许可

- 版本：**V1.1**（V1.0 全部能力 + 发现/月度调研/想买清单/重点候选/自动月报与失败重试邮件 + 层位照片/离线扫码/已购转馆藏；详见两份 V1.1 使用说明）。
- 仓库暂未附带开源许可证；如计划开源，请补充 `LICENSE` 并确认第三方依赖许可。
