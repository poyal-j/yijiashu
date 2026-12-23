# 「一架书」首期（V1.0-P0）API 契约与开发约定

> 适用范围：V1.0 首期，重点验证「真实书背 EAN-13 扫码 → DeepSeek 联网查询 → 自动入库 → P0 50 本验证」。
>
> **P0 已归档（2026-12-17）**：P0 验证已结束，生产环境 `P0_VALIDATION_ENABLED=false` 时 `/api/p0/*` 不再注册（404），`/api/meta` 的 `p0.enabled=false`、`sample_types=[]`，扫码 `mode=p0` 返回 `422 P0_CLOSED`；已完成/归档批次样本冻结。以下第 7 节 P0 接口与口径保留为历史契约/复测参考；关闭范围与复测开关见 `docs/P0-归档说明.md`。
> 设计基线：`../一架书-产品设计方案.md`（以工作区根目录文件为准）与 `visual/一架书-UI原型.html`。
> 本文件是前后端并行开发的接口约定；若实现时确需调整，先更新本文件并通知对方。

## 0. 首期范围

**首期必须完成**
- 3 个独立账号登录 / 退出 / 修改密码（账号由部署初始化，不开放注册）。
- 认证后的书库浏览、搜索、筛选、封面/列表切换、图书详情。
- 真实摄像头 EAN-13 扫码：连续录入（连续 / 新增图书）+ 快速查重 + 手动输入 ISBN。
- ISBN 校验（978/979 + 校验位；ISBN-10 归一化；原始条码保留）；本地查重、重复版本面板、新增复本、撤销上一条、完成当前层。
- 新 ISBN 创建书目记录（及实体册）并入队；独立 worker 调用 DeepSeek 联网检索与结构化核对；自动回填；`查询中 / 已完善 / 待核对 / 待补充 / 未匹配` 状态。
- P0 验证批次：7 类样本、50 本目标、扫码录入、逐本人工核对、指标自动统计、Excel/CSV 导出、采购结论。
- 来源可追溯、ISBN 不可被 AI 修改、关键字段来源校验、冲突/缺项标记、封面下载与文字封面回退。
- AI 用量、成本估算、首次建库预算与月度预算。

**首期暂不完成（后续迭代，不在本期验收）**
- 电子书上传/阅读、Excel/CSV 批量导入、完整书架层管理/移动/卖出、月度发现/想买清单、成员停用/新增完整界面、备份恢复、离线队列、Capacitor APK。
- 页面中不得把上述功能伪装成已可用；可展示为“V1.1 开放”占位或直接隐藏。

## 1. 通用约定

- API 前缀：`/api`；静态 PWA 由同一后端根路径提供，同源部署，不做 CORS。
- 请求/响应均为 UTF-8 JSON（导出、封面、图片除外）。
- **Cookie 会话**：登录后设置 `yj_session`（HttpOnly，SameSite=Lax，HTTPS 下 Secure）。前端 fetch 需要 `credentials: 'same-origin'`（同源默认即可）。
- **CSRF 防护**：所有 `POST / PATCH / PUT / DELETE` 请求（含登录）必须带请求头：
  `X-Yijiashu-Request: 1`。缺少时返回 403。
- 未登录访问 `/api/*`（除公开接口）返回 401。
- 错误统一结构：
  ```json
  { "code": "ERROR_CODE", "message": "面向用户的中文说明", "details": {} }
  ```
  常见 code：`UNAUTHENTICATED`、`FORBIDDEN`、`VALIDATION_ERROR`、`INVALID_ISBN`、`NOT_FOUND`、`SESSION_CLOSED`、`UNDO_NOT_AVAILABLE`、`VERSION_CONFLICT`、`BUDGET_EXHAUSTED`、`LOGIN_RATE_LIMITED`、`INTERNAL_ERROR`。
- 时间：ISO 8601 UTC，带 `Z` 或偏移；前端按浏览器本地时区显示。`publish_date` 保留来源精度（`YYYY-MM-DD` / `YYYY-MM` / `YYYY`）。
- 主键：整数自增。`client_uuid` 为前端生成的 UUID，用于幂等。
- 金额：人民币元，保留 4～6 位小数；所有显示标注“估算，以服务商账单为准”。
- 封面：`cover_url` 为 `"/api/covers/{edition_id}?v={version}"` 或 `null`；手动上传/拍摄时为 `"?v={version}&manual=1"`；需要登录 Cookie，未登录返回 401。前端加载失败或为 null 时使用稳定文字封面。
- 公开接口：`GET /healthz`、`GET /api/meta/public`、`POST /api/auth/login`（登录本身需要公开访问，但仍需 CSRF 请求头）。
- 模型/密钥：`DEEPSEEK_API_KEY` 只存在于服务端 `.env` 或环境变量，任何接口、日志、导出、前端都不得返回明文；设置页只显示是否配置与脱敏串。

## 2. 账号与元信息

### 2.1 登录
`POST /api/auth/login`　body：`{ "username": "lin", "password": "..." }`
- 成功：`{ "user": User }`，并设置 `yj_session` Cookie。
- 失败：401 `{ code: "INVALID_CREDENTIALS", message: "账号或密码不正确" }`。
- 同一 IP + 账号 15 分钟内连续失败 5 次后：429 `LOGIN_RATE_LIMITED`（成功登录后清零）。

`User`：
```json
{ "id": 1, "username": "lin", "display_name": "小林", "active": true, "created_at": "2026-12-17T02:00:00Z" }
```

### 2.2 其余认证接口
- `GET /api/auth/me` → `{ "user": User }`
- `POST /api/auth/logout` → `{ "ok": true }`；清除 Cookie。
- `POST /api/auth/change-password` body `{ "current_password": "...", "new_password": "..." }` → `{ "ok": true }`；成功后其他会话失效。
- `GET /api/members` → `{ "items": [User] }`
- `POST /api/members` body `{ "username", "display_name", "password" }` → `{ "user": User }`（内部创建；本期可不做 UI）
- `PATCH /api/members/{id}` body `{ "display_name"?, "active"?, "password"? }` → `{ "user": User }`（内部管理；本期可不做 UI）

### 2.3 公开元信息
`GET /api/meta/public` →
```json
{
  "app_name": "一架书",
  "version": "1.0.0-p0",
  "environment": "development",
  "dev_credentials": [
    { "username": "lin", "display_name": "小林", "password": "test-password-2026" }
  ]
}
```
`dev_credentials` 仅在 `DEV_SHOW_CREDENTIALS=true` 时返回；生产环境必须为空数组或省略。

### 2.4 登录后元信息
`GET /api/meta` →
```json
{
  "app_name": "一架书",
  "version": "1.0.0-p0",
  "user": { "id": 1, "username": "lin", "display_name": "小林" },
  "taxonomy": [
    { "id": 1, "name": "基础医学", "children": [{ "id": 2, "name": "解剖学" }] }
  ],
  "sample_types": [
    { "key": "general_management", "label": "普通管理类图书", "target": 10 }
  ],
  "p0": { "active_batch": { "id": 1, "name": "V1.0 P0 真实验证", "status": "active", "verified_count": 0, "target_total": 50 } },
  "ai": { "provider": "deepseek", "model": "deepseek-flash", "lookup_mode": "search_api", "configured": true },
  "stats": { "on_shelf_copies": 0, "key_editions": 0, "ebook_editions": 0, "total_editions": 0, "total_copies": 0 }
}
```
`GET /api/stats/overview` 返回 `stats` 同结构（可含 P0 进度）。

## 3. 书架

`GET /api/shelves` →
```json
{
  "items": [
    {
      "id": 1, "code": "A", "name": "A 号书架", "sort_order": 1,
      "levels": [
        { "id": 1, "code": "A01", "level_no": 1, "book_count": 12 }
      ]
    }
  ]
}
```
默认初始化 A～E 共 5 个书架、每架 5 层（A01～E05），共 25 层；后续可管理。

`GET /api/shelves/levels/{code}`（如 `A01`）→
```json
{
  "code": "A01", "shelf_code": "A", "level_no": 1, "label": "A 架第 1 层",
  "book_count": 2,
  "books": [
    {
      "copy_id": 3, "shelf_order": 1, "edition_id": 5,
      "title": "医学统计学", "authors": [{ "name": "李康", "role": "主编" }],
      "edition_statement": "第8版", "cover_url": "/api/covers/5?v=2", "info_status": "complete"
    }
  ]
}
```
`books` 按 `shelf_order` 升序；仅包含 `status=on_shelf` 的实体册。

## 4. 扫码

### 4.1 本地查重（快速查重 / 新书预检，不产生费用）
`GET /api/scan/check?isbn={raw}`（也接受 `raw_barcode` 参数）
- 无论输入是 EAN-13 还是 ISBN-10，均先归一化。输入含连字符/空格也可。
- 返回 200：
  ```json
  {
    "valid": true,
    "isbn13": "9787117363310",
    "isbn10": "7117363312",
    "raw_isbn": "9787117363310",
    "error": null,
    "exists": true,
    "message": "已收藏此版本",
    "on_shelf_count": 1,
    "sold_count": 0,
    "uncollected_count": 0,
    "editions": [EditionDetail],
    "other_versions": []
  }
  ```
- 无效输入仍返回 200，但 `valid:false`、`editions: []`、`error:{ "code": "INVALID_ISBN", "message": "..." }`。
- `message` 口径：
  - 有在架：`"已收藏此版本"`
  - 只有在已卖出：`"曾经收藏，已于 YYYY-MM 卖出，最后位置 {last_location_code}"`
  - 只有未收藏书目：`"已有书目记录（未收藏）"`
  - 不存在：`"工作室未收藏此书"`
- `other_versions` 本期可返回 `[]`（同名其他版本后续补全）。
- **此接口绝不创建书目、实体册或 AI 任务。**

### 4.2 创建扫码会话
`POST /api/scan/sessions` body：
```json
{ "mode": "continuous", "target_level_code": "A01", "p0_batch_id": null, "device_id": "uuid" }
```
- `mode`：`continuous`（连续录入）、`add`（新增图书）、`p0`（P0 验证扫码）。
- `continuous` / `add` 必须提供存在且有效的 `target_level_code`，否则 422。
- `p0` 必须提供 `p0_batch_id`，且 `target_level_code` 置空/忽略。
- 成功：`{ "session": ScanSession }`
```json
{
  "id": 1, "mode": "continuous", "target_level_code": "A01", "p0_batch_id": null,
  "device_id": "uuid", "created_by": 1, "started_at": "2026-12-17T02:10:00Z",
  "finished_at": null, "scanned_count": 0
}
```

### 4.3 提交扫码（幂等创建）
`POST /api/scan/entries` body：
```json
{
  "session_id": 1,
  "client_uuid": "3f2b...",
  "raw_barcode": "9787117363310",
  "p0_sample_type": null
}
```
- `client_uuid` 全局唯一幂等键：重复提交返回首次结果（同一 entry、edition、job 不重复创建）。
- 若会话已 `finished_at`：409 `SESSION_CLOSED`。
- 若 ISBN 无效：422 `{ "code": "INVALID_ISBN", "message": "...", "details": { "raw_barcode": "...", "reason": "..." } }`；不创建任何记录。
- 处理规则：
  - **continuous / add 且本地已有同 ISBN 书目**：不自动新增实体册，不触发 AI。写入 `scan_entries`（`result="duplicate"`），返回 `action:"duplicate"`、`duplicate:true`、`edition`（含 copies 与 status）、`copy:null`、`job:null`。前端弹“已收藏此版本”面板，提供“新增一本复本 / 查看馆藏 / 取消”。新增复本调用 4.6。
  - **continuous / add 且本地无记录**：在目标层追加实体册，创建书目（`info_status="querying"`），创建查询任务（预算充足时）；返回 `action:"created"`。
  - **p0 模式**：不创建实体册、不占架位；创建（或复用）书目记录与查询任务；创建 P0 样本（`sample_type` 必填）；样本与书目/任务关联。同一批次同一 ISBN 已存在样本时返回 `action:"duplicate"`、`duplicate:true`、已有 `p0_sample`，不重复查询/创建。
  - 目标层已有书时，新实体册 `shelf_order` 追加到层末尾；顺序整理在同一事务内完成。
  - 预算已用尽：书目/实体册/样本仍创建，但不创建任务；`job:null`、`budget_paused:true`，书目 `info_status="pending_info"`。前端需提示。P0 样本状态记为 `failed`（error 说明预算暂停），可由提高预算后“重新获取资料”恢复。
- 响应：
  ```json
  {
    "entry": {
      "id": 10, "client_uuid": "3f2b...", "raw_barcode": "9787117363310",
      "isbn13": "9787117363310", "result": "created",
      "edition_id": 5, "copy_id": 3, "p0_sample_id": null,
      "scanned_at": "2026-12-17T02:10:05Z", "error": null
    },
    "action": "created",
    "duplicate": false,
    "isbn": { "isbn13": "9787117363310", "isbn10": "7117363312", "raw_isbn": "9787117363310" },
    "edition": EditionDetail,
    "copy": Copy | null,
    "job": JobSummary | null,
    "p0_sample": P0SampleListItem | null,
    "budget_paused": false
  }
  ```
  `entry.result` 取值：`created` / `duplicate`。

### 4.4 撤销上一条
`POST /api/scan/sessions/{session_id}/undo`（无 body）
- 只允许撤销当前会话**最后一条、尚未封存、且查询任务尚未开始执行**的记录。
- 成功：`{ "ok": true, "undone_entry_id": 10, "message": "已撤销上一本" }`；同时清理对应未引用的实体册/书目/P0 样本，并取消 queued 任务。
- 若最后一条的任务已 running/succeeded 或会话已封存：409 `UNDO_NOT_AVAILABLE`，message 说明“资料查询已开始，请到详情页处理”。
- 前端在“本次记录”中只对最后一条展示撤销；封存后不提供。

### 4.5 完成并封存当前层
`POST /api/scan/sessions/{session_id}/finish` → 
```json
{
  "session": { "id": 1, "finished_at": "2026-12-17T02:20:00Z", "scanned_count": 12 },
  "summary": { "scanned_count": 12, "created_count": 10, "duplicate_count": 2, "p0_sample_count": 0 }
}
```
- 封存后该会话不能再提交 / 撤销。前端随后选择下一层并创建新会话，或返回 P0 页面。
- P0 会话完成后返回 P0 页面。

### 4.6 快速查重与新增图书的前端流程
- **快速查重**：不创建会话；每次识别调用 `GET /api/scan/check`；显示是否收藏、所在架号、其他版本、电子版、已卖出提醒；未命中显示“工作室未收藏此书”，**不自动调用 AI**；提供“录入为新书”跳转到新增图书模式。
- **新增图书**：先 `GET /api/scan/check` 预检；未命中则展示确认上架位置 → 创建 `mode="add"` 会话 → 提交扫码；命中则走重复面板。若用户取消，不留下任何记录。
- **连续录入**：先选目标层 → 创建 `mode="continuous"` 会话 → 逐本提交；每本立即显示识别/查询状态，不等待 AI；扫码不阻塞。

### 4.7 新增复本
`POST /api/editions/{edition_id}/copies` body：
```json
{ "client_uuid": "uuid", "shelf_level_code": "A01", "volume_label": null, "scan_session_id": 1 }
```
- 幂等：同 `client_uuid` 返回同一实体册。
- 追加到目标层末尾，返回 `{ "copy": Copy, "edition": EditionDetail }`。
- 用于重复面板的“新增一本复本”。不创建新书目、不重复 AI 查询。

### 4.8 常见 `Copy`
```json
{
  "id": 3, "edition_id": 5, "volume_label": null,
  "status": "on_shelf",
  "shelf_level_code": "A01", "shelf_order": 1, "location_label": "A 架第 1 层，左起第 1 本",
  "last_location_code": null, "sold_at": null, "sold_note": null,
  "acquired_at": "2026-12-17T02:10:05Z", "created_at": "2026-12-17T02:10:05Z"
}
```

## 5. 书目 / 书库

### 5.1 列表与搜索
`GET /api/editions`
查询参数：
- `q`：搜索词（书名、副标题、作者、出版社、ISBN、分类、标签；ISBN 忽略连字符和空格；大小写不敏感；中文子串）。
- `filter`：`all`（默认）| `on_shelf` | `key` | `ebook`。
- `status`：`on_shelf` / `sold` / `uncollected`，可逗号分隔多个（进一步筛选）。
- `category_l1`：一级分类名称（如 `医院管理`）。
- `shelf`：书架字母（`A`～`E`）；只筛在架于该书架的书目。
- `key_flag`：`true`。
- `has_ebook`：`true`（本期无电子书，恒为空）。
- `page`（默认 1）、`page_size`（默认 50，最大 100）。
- 排序：ISBN 精确命中 → 书名精确 → 书名前缀 → 书名包含 → 其他；同分时在架优先、最近更新优先。

响应：
```json
{
  "items": [BookListItem],
  "total": 12,
  "page": 1,
  "page_size": 50
}
```
`BookListItem`：
```json
{
  "id": 5, "isbn13": "9787117363310", "title": "医学统计学",
  "subtitle": null, "edition_statement": "第8版",
  "authors": [{ "name": "李康", "role": "主编" }],
  "publisher": "人民卫生出版社", "publish_date": "2024-05",
  "category_l1": "医学科研", "category_l2": "医学统计",
  "tags": ["医学统计", "医学教材"],
  "info_status": "complete", "ebook_status": "missing", "key_flag": false,
  "cover_url": "/api/covers/5?v=3",
  "location": "A01", "location_label": "A 架第 1 层，左起第 1 本",
  "status_summary": "on_shelf",
  "copy_count": 1, "on_shelf_count": 1, "sold_count": 0, "uncollected_count": 0,
  "updated_at": "2026-12-17T02:11:00Z"
}
```
- `status_summary`：`on_shelf`（至少有 1 册在架，优先）| `sold`（全部已卖出）| `uncollected`（无实体册）。P0 样本书目无实体册 → `uncollected`，仍出现在“全部”中，不出现在“在书架”中。
- `BookListItem` 的 `location` 取第一个在架实体册的架号；无在架则为 null。

### 5.2 详情
`GET /api/editions/{id}` → `EditionDetail`：
```json
{
  "id": 5, "isbn13": "9787117363310", "isbn10": "7117363312", "raw_isbn": "9787117363310",
  "title": "医学统计学", "subtitle": null, "original_title": null, "edition_statement": "第8版",
  "authors": [{ "name": "李康", "role": "主编" }, { "name": "贺佳", "role": "主编" }],
  "publisher": "人民卫生出版社", "publish_date": null,
  "binding": "平装", "pages": "204", "price": "58.00", "language": "zh-CN",
  "set_name": "全国高等学校五年制本科临床医学专业第十轮规划教材",
  "volume_label": null, "volume_index": null, "volume_total": null,
  "category_l1": "医学科研", "category_l2": "医学统计",
  "tags": ["医学统计", "医学教材"],
  "info_status": "needs_review", "ebook_status": "missing",
  "key_flag": false, "key_source": null,
  "cover_url": "/api/covers/5?v=3", "cover_source_url": "https://img.cppinfo.cn/...",
  "description": "……", "author_bio": "……",
  "ai_summary": "（ai_generated）……",
  "toc": [{ "level": 1, "title": "第一章 绪论" }],
  "missing_fields": ["subtitle", "publish_date", "cover_url"],
  "conflicts": [
    { "field": "publish_date", "values": ["2024-05", "2024-07"], "sources": ["http://...", "https://..."] }
  ],
  "sources": [
    { "field": "title", "url": "http://book.cppinfo.cn/...", "source_type": "authoritative_bibliography", "retrieved_at": "2026-12-17T02:10:10Z", "quote": "书名： 医学统计学(第8版)" }
  ],
  "search_evidence": [
    { "url": "http://book.cppinfo.cn/...", "title": "医学统计学(第8版)", "source_type": "authoritative_bibliography", "supports": ["title", "authors"] }
  ],
  "candidates": [],
  "last_fetched_at": "2026-12-17T02:10:12Z",
  "created_at": "2026-12-17T02:10:05Z", "updated_at": "2026-12-17T02:10:12Z", "version": 3,
  "copies": [Copy],
  "status_summary": "uncollected", "on_shelf_count": 0, "sold_count": 0, "uncollected_count": 0,
  "active_job": JobSummary | null, "last_job": JobSummary | null,
  "manual_fields": [],
  "p0_sample_ids": [7]
}
```
说明：
- `info_status`：`querying` 查询中 | `complete` 已完善 | `needs_review` 待核对 | `pending_info` 待补充 | `not_found` 未匹配。
- `status_summary` 与计数按实体册计算；`uncollected_count` 仅统计显式 `status=uncollected` 的实体册，无实体册时仍为 `uncollected` 汇总。
- `copies` 包含所有状态实体册。P0 样本没有实体册时 `copies: []`。
- `sources` 服务端物化：`url` 必须来自真实检索来源；`source_type` 取值：`publisher_official` / `library_catalog` / `authoritative_bibliography` / `bookseller` / `other_public`。
- 若来源之间字段冲突：**冲突字段不自动写入**（保持 null 或人工已有值），只在 `conflicts` 中保留不同取值与真实来源；其余通过校验的字段正常写入，`info_status=needs_review`。上例中 `publish_date` 冲突（2024-05/2024-07）因此为 null。人工在 PATCH 中明确指定该字段后，对应冲突解除。
- 未匹配（`not_found`）时事实字段为空；不得出现编造信息。
- 来源/冲突/缺项/候选来自服务端校验后的存储，不用模型自评 `confidence` 做状态判定。

### 5.3 编辑资料
`PATCH /api/editions/{id}` body（只提交要改的字段）：
```json
{
  "version": 3,
  "title": "医学统计学",
  "authors": [{ "name": "李康", "role": "主编" }],
  "publisher": "人民卫生出版社",
  "publish_date": "2024-05",
  "edition_statement": "第8版",
  "category_l1": "医学科研",
  "category_l2": "医学统计",
  "tags": ["医学统计"],
  "description": "……",
  "toc": [{ "level": 1, "title": "第一章 绪论" }]
}
```
- 可编辑字段：`title`、`subtitle`、`original_title`、`edition_statement`、`authors`、`publisher`、`publish_date`、`binding`、`pages`、`price`、`language`、`set_name`、`volume_label`、`volume_index`、`volume_total`、`description`、`author_bio`、`toc`、`category_l1`、`category_l2`、`tags`。
- ISBN 字段不可编辑；请求中出现将被忽略（或 400）。`isbn13`/`raw_isbn` 永久保留。
- `pages` 与 `price` 在响应中统一为**字符串**（如 `"204"`、`"58.00"`）；PATCH 请求兼容数字或字符串，服务端归一化为字符串保存。
- 乐观锁：提交 `version` 与当前不一致 → 409 `VERSION_CONFLICT`，`details.current_version`；前端提示刷新。不传 `version` 时仍可保存，但前端应传。
- 修改的字段记入 `manual_fields`，后续 AI 回填不得覆盖这些字段。
- 保存人工修改后，`info_status` 重新计算：核心字段齐全且无未解决冲突 → `complete`；核心缺项 → `pending_info`；仍有冲突 → `needs_review`。若存在未解决冲突，人工修改冲突字段后由后端移除该冲突（如果该字段被人工指定）。
- 成功返回更新后的 `EditionDetail`。
- 关联的未核对 P0 样本自动标记 `intervention_required=true`（人工编辑视为干预）。

### 5.4 重新获取资料
`POST /api/editions/{id}/refresh`（无 body）→ `{ "job": JobSummary, "edition": EditionDetail }`
- 若已有 queued/running 查询任务，直接返回该任务，不重复入队。
- 预算不足 → 409 `BUDGET_EXHAUSTED`。
- `info_status` 若已有数据则保持原状态，同时通过 `active_job` 显示查询中；新书目状态由 `querying` 开始。查询失败时保留原数据并记录 job.error。
- 不覆盖 `manual_fields` 中的字段。重复查询会重新计费。
- 查询完成/失败后，前端通过轮询 `/api/jobs/{id}` 或重新获取详情感知。

### 5.5 重点标记（简单人工切换；AI 候选 V1.1）
`POST /api/editions/{id}/key` body `{ "key_flag": true }` → `{ "edition": EditionDetail }`；记录 `key_source="manual"` 与审计日志。

### 5.6 封面
`GET /api/covers/{edition_id}` → JPEG/PNG 图片流；未登录 401，不存在 404。响应头可设 `Cache-Control: private, max-age=3600`。

**手动上传/拍摄封面（V1.0 增补）**

- `POST /api/editions/{id}/cover`，`multipart/form-data`，文件字段名 `file`；需要登录 Cookie + `X-Yijiashu-Request: 1`。成功 `200` → `{ "edition": EditionDetail }`，其中 `cover_source_url="manual"`、`cover_url="/api/covers/{id}?v={version}&manual=1"`、`version` 递增。
  - 接受 JPG/PNG/WebP 等真实图片（Pillow 校验）；不限制书封比例，保留原图比例后转 JPEG、去 EXIF；最长边 ≤1600、高 ≤2400、像素 ≤6000 万；原图 ≤12MB（配置 `COVER_UPLOAD_MAX_BYTES`）。
  - 失败：`422 INVALID_COVER_IMAGE`（损坏/非图片/过小/过大像素）、`422 COVER_TOO_LARGE`；未登录 `401`。错误体沿用统一 `{code,message,details}`。
  - 旧封面文件在成功替换后清理；审计 `edition.cover.upload`；不改 P0 样本的版本核对记录与人工干预标记。
- `DELETE /api/editions/{id}/cover` → `{ "edition": EditionDetail }`；移除当前封面（`cover_path=null`、`cover_source_url=null`、版本 +1）、删除文件、审计 `edition.cover.remove`；回退文字封面。
- **手动优先**：`cover_source_url` 以 `manual` 开头时，后台“重新获取资料”不抓取/不覆盖封面（任务执行期间用户刚上传的并发情况也会在应用结果前二次查库跳过）；移除封面后恢复自动抓取可能。
- 前端 `BookCover` 识别 `cover_url` 中的 `manual=1`，对用户手动封面跳过自动抓取图的宽高比/亮度过滤；展示框仍按 2:3 `object-fit: cover` 居中裁切。

### 5.7 无 ISBN 图书手动入库（V1.0 增补）

`POST /api/editions/manual`，JSON；需要登录 Cookie + `X-Yijiashu-Request: 1`。用于没有 ISBN 的藏书（内部资料/老书等），不经过扫码/查重，不创建查询任务。

请求字段（`title`、`shelf_level_code` 必填）：
```json
{
  "title": "无 ISBN 的院内管理旧书",
  "subtitle": "内部资料",
  "authors": [{"name": "张三", "role": "主编"}],
  "publisher": "内部出版社",
  "publish_date": "1998-05",
  "edition_statement": "第1版",
  "binding": "平装", "pages": "204", "price": "12.50", "language": "zh-CN",
  "description": "……", "toc": [{"level": 1, "title": "第一章"}],
  "category_l1": "医院管理", "category_l2": "医院运营",
  "tags": ["内部资料"], "shelf_level_code": "A03", "client_uuid": "uuid"
}
```
响应 `200`：
```json
{ "edition": EditionDetail, "copy": Copy, "duplicate": false }
```
- **不伪造 ISBN**：`isbn13`/`isbn10`/`raw_isbn` 均为 `null`；`EditionDetail.isbn13` 与 `BookListItem.isbn13` 类型为 `string | null`。
- 创建书目 + 在架实体册（`status=on_shelf`），追加到 `shelf_level_code` 最右侧（`max(shelf_order)+1`）；`client_uuid` 相同重试返回已有记录（`duplicate=true`），不重复建书/复本。
- 不创建 `lookup` 任务，不产生 AI 费用；`auto_filled=false`、`sources_json=[]`；人工填写字段记入 `manual_fields_json`；`info_status`：核心字段（title/authors/publisher/publish_date/edition_statement）齐全为 `complete`，否则 `pending_info`；无冲突。
- 后续可正常 `PATCH /api/editions/{id}`、`POST /api/editions/{id}/cover`；**`POST /api/editions/{id}/refresh` 对无 ISBN 图书返回 `422 NO_ISBN`**；不进入 P0 验证。
- 错误：空书名/无效架位 422 `VALIDATION_ERROR`；未知架层 422；未登录 401。审计 `edition.manual_create`。

## 6. 任务与 AI 设置

### 6.1 任务
`JobSummary`：
```json
{
  "id": 12, "type": "lookup",
  "status": "queued", "target_type": "edition", "target_id": 5,
  "attempts": 0, "max_attempts": 3,
  "error": null, "created_at": "2026-12-17T02:10:05Z",
  "started_at": null, "finished_at": null,
  "result": null
}
```
- `status`：`queued` | `running` | `succeeded` | `needs_review` | `failed` | `canceled`。
- 任务状态映射：书目 `complete` / `pending_info` / `not_found` → 任务 `succeeded`；`needs_review` → 任务 `needs_review`；技术失败（重试耗尽）→ `failed`；撤销取消 → `canceled`。
- `GET /api/jobs/{id}` → `{ "job": JobSummary }`
- `GET /api/jobs?ids=12,13` → `{ "items": [JobSummary] }`（用于扫码记录/P0 轮询）
- 重试失败任务：调用 `POST /api/editions/{id}/refresh`（新建任务）。

### 6.2 AI 设置与用量
`GET /api/settings/ai`：
```json
{
  "provider": "deepseek",
  "base_url": "https://api.deepseek.com",
  "model": "deepseek-flash",
  "lookup_mode": "search_api",
  "lookup_modes": [
    { "value": "search_api", "label": "Search API 检索 + 结构化核对（推荐）" },
    { "value": "web_tools", "label": "服务端联网工具 + 单次核对（实验）" }
  ],
  "api_key_configured": true,
  "api_key_masked": "sk-••••••••1234",
  "monthly_budget_cny": 10.0,
  "first_build_budget_cny": 100.0,
  "monthly_spent_cny": 0.0,
  "first_build_spent_cny": 0.0,
  "monthly_calls": 0,
  "first_build_calls": 0,
  "budget_paused": { "monthly": false, "first_build": false },
  "peak_pricing": true,
  "pricing": {
    "note": "DeepSeek Flash 高峰/空闲按北京时间区分；Search API 5 元/千次成功请求。实际以服务商账单为准。",
    "peak": { "input_cache_miss_per_m": 2.0, "input_cache_hit_per_m": 0.04, "output_per_m": 8.0, "search_per_request": 0.005 },
    "off_peak": { "input_cache_miss_per_m": 1.0, "input_cache_hit_per_m": 0.02, "output_per_m": 4.0, "search_per_request": 0.005 }
  },
  "recent_usage": [
    {
      "id": 1, "purpose": "lookup_extract", "model": "deepseek-flash",
      "input_tokens": 7168, "output_tokens": 1584, "cached_tokens": 0,
      "search_requests": 0, "cost_estimate": 0.027, "job_id": 12,
      "created_at": "2026-12-17T02:10:12Z"
    }
  ]
}
```
`PATCH /api/settings/ai` body `{ "monthly_budget_cny"?, "first_build_budget_cny"?, "lookup_mode"? }` → 同 GET 结构。
- 预算规则：图书资料查询（含 P0、常规入库、重新获取）使用**首次建库一次性预算**（默认 ¥100）；达到后暂停新的自动资料查询并提示。月度预算（默认 ¥10）用于后续月度调研等任务。扫码、查重、编辑、上架不受暂停影响。
- 用量按任务记录：字段 `purpose` 为 `lookup_search`（Search API）、`lookup_extract`（结构化核对）、`lookup_web`（联网工具实验）；预算桶为 `first_build`（本期）。成本估算基于返回的 `usage` 与调用时价格快照；Search API 每次成功请求 ¥0.005；所有金额为估算。

## 7. P0 / 入库验证

> **两种批次模式（当前执行 `shelf`，原 7 类方案保留为可选/历史）**
> - `category`：原 7 类 × 50 本抽样；样本只创建书目、不建实体册；`target_total=50`。
> - `shelf`（当前正式验证）：**按架层真实入库顺序验证**。样本 = 指定架层全部在架实体册对应的唯一 ISBN（同书多册只生成一个样本），顺序 = `copies.shelf_order`；不分类、不预设 50；`target_total = 当前样本数`；全部样本核对完成即 `categories_complete=true`（字段名保留兼容）。批次用 `P0Batch.note = "shelf_level=A01"` 标识（无需新增数据库列），样本类型为 `shelf_A01`，`sample_type_label = "A01 入库验证"`。
> - shelf 批次的样本由 `scripts/sync_shelf_validation.py` 或 `POST /api/p0/batches/{id}/sync-shelf` 从该层真实入库记录同步；只补新增书目，不改变实体册/顺序；旧 active 批次归档。shelf 批次不接受 P0 扫码与手动添加。

### 7.1 样本类型（category 模式固定 7 类；shelf 模式为单个 `shelf_<level>`）
| key | 名称 | 目标数量 |
|---|---|---:|
| `general_management` | 普通管理类图书 | 10 |
| `medical_textbook` | 医学教材 | 10 |
| `hospital_management` | 医院管理专业图书 | 10 |
| `old_edition` | 出版年代较早的图书 | 5 |
| `same_title_editions` | 不同版次的同名书籍 | 5 |
| `sets_volumes` | 套装及分册 | 5 |
| `rare_specialist` | 相对冷门的专业书 | 5 |
| **合计** | | **50** |

### 7.2 批次与列表
- `GET /api/p0/batches` → `{ "items": [{ "id": 1, "name": "V1.0 P0 真实验证", "status": "active", "mode": "category", "shelf_level_code": null, "created_at": "...", "completed_at": null, "total_samples": 0, "verified_count": 0, "target_total": 50 }] }`。shelf 批次返回 `mode="shelf"`、`shelf_level_code="A01"`、`target_total=<当前样本数>`。
- `POST /api/p0/batches` body `{ "name": "..." }` → `{ "batch": {...} }`（创建 category 批次；shelf 批次由同步脚本/接口创建）。
- `GET /api/p0/batches/{id}` → `P0BatchDetail`：
```json
{
  "batch": { "id": 2, "name": "A01 入库验证", "status": "active", "note": "shelf_level=A01", "mode": "shelf", "shelf_level_code": "A01", "created_at": "...", "completed_at": null },
  "mode": "shelf", "shelf_level_code": "A01", "target_total": 3, "shelf_copies_count": 3,
  "types": [
    { "key": "shelf_A01", "label": "A01 入库验证", "target": 3, "scanned": 3, "verified": 1 }
  ],
  "counts": {
    "total_scanned": 3, "pending_lookup": 0, "ready": 2, "failed": 0,
    "verified": 1, "remaining_to_target": 2
  },
  "metrics": P0Metrics,
  "conclusion": P0Conclusion,
  "samples": [P0SampleListItem]
}
```
（category 模式为 7 类 `types`；shelf 模式只有一项，`target`/`scanned` 为当前唯一书目样本数，`verified` 为已核对数；`shelf_copies_count` 为该层实体册数，可能大于唯一书目数。）
- `POST /api/p0/batches/{id}/sync-shelf`（仅 shelf 批次）：按该批次 `shelf_level_code` 读取当前在架实体册并补新增样本，返回最新 `P0BatchDetail`（附 `sync: { created, level_code, copies, unique_editions, new_samples }`）；不改实体册、顺序与已核对样本；新增样本使批次回到 active/in_progress。
- shelf 批次在 A01 新增实体册后需再次同步，才能把新增书目纳入验证清单；删除 shelf 样本仅移出验证清单，不删除实体册。

`P0SampleListItem`：
```json
{
  "id": 7, "batch_id": 1,
  "sample_type": "medical_textbook", "sample_type_label": "医学教材",
  "isbn13": "9787117363310", "raw_barcode": "9787117363310",
  "edition_id": 5, "job_id": 12,
  "status": "ready",
  "info_status": "complete",
  "ai_title": "医学统计学", "ai_edition_statement": "第8版",
  "ai_authors": [{ "name": "李康", "role": "主编" }],
  "ai_publisher": "人民卫生出版社", "ai_publish_date": "2024-05",
  "cover_url": "/api/covers/5?v=3",
  "source_count": 6, "evidence_ok": true, "core_sources_ok": true,
  "auto_filled": true, "auto_completed": true,
  "intervention_required": false, "intervention_override": null,
  "correct_version": null, "verified_at": null, "verified_by_name": null,
  "expected_title": null, "expected_author": null, "expected_publisher": null,
  "expected_edition": null, "expected_publish_date": null,
  "verification_note": null,
  "cost_estimate": 0.0321, "duration_ms": 8200,
  "cover_obtained": true, "toc_obtained": true,
  "created_at": "...", "error": null
}
```
字段说明：
- `status`：`pending`（查询中/排队）| `ready`（查询完成，待核对或已核对前）| `failed`（查询失败/预算暂停）| `verified`（已核对）。若 `correct_version` 非空即为 `verified`。
- `auto_completed`：查询完成时书目是否达到“已完善”。
- `auto_filled`：是否自动写入了 AI 提供的书目事实（title/authors/publisher/edition 等）。未匹配/歧义未填/失败为 false。
- `intervention_required`：最终是否需人工干预 = `intervention_override`（若人工设置）否则 `!auto_completed`（或人工编辑过 → true）。
- `correct_version`：`true` 版本正确；`false` 版本错误/未匹配；`null` 未核对。
- `verified_by_name`、`verified_at`：核对人/时间。
- `cost_estimate`：该样本对应查询（Search API + 模型调用）的估算总费用（含重试，含同 ISBN 的既有查询结果时沿用该次成本）。
- `duration_ms`：从开始处理到查询完成耗时（不含排队等待）；失败/未完成可为 null。
- `error`：查询失败或预算暂停原因；未完成时可能为 null。
- `evidence_ok`：是否真的检索并返回可追溯来源；`core_sources_ok`：title / authors / publisher 均有真实来源映射。
- `cover_obtained`、`toc_obtained`：查询完成时快照，可由人工在核对时覆盖。

### 7.3 手动添加样本（category 模式备用入口；shelf 模式不支持）
`POST /api/p0/batches/{id}/samples` body：
```json
{ "isbn": "9787117363310", "sample_type": "medical_textbook", "raw_barcode": "9787117363310" }
```
- 校验 ISBN；同批次同 ISBN 已存在样本 → 返回已有样本并 `duplicate:true`，不重复查询。
- 创建/复用未收藏书目、入队查询、创建样本；不创建实体册。
- 响应：`{ "sample": P0SampleListItem, "edition": EditionDetail, "job": JobSummary | null, "duplicate": false, "budget_paused": false }`
- 无效 ISBN → 422 `INVALID_ISBN`。
- shelf 批次调用此接口 → 422 `VALIDATION_ERROR`（应由 A01 入库记录同步，不允许手动加样本）；shelf 批次也不接受 `mode=p0` 扫码会话（422，提示使用连续录入）。

### 7.4 人工核对
`PATCH /api/p0/samples/{id}` body（只提交要改的字段）：
```json
{
  "correct_version": true,
  "intervention_required": false,
  "verification_note": "封面、版次与实物一致",
  "expected_title": "医学统计学",
  "expected_author": "李康、贺佳",
  "expected_publisher": "人民卫生出版社",
  "expected_edition": "第8版",
  "expected_publish_date": "2024-05",
  "cover_obtained": true,
  "toc_obtained": true,
  "sources_ok": true
}
```
- 提交 `correct_version` 为 `true`/`false` 即标记已核对，记录当前用户与时间；传 `null` 可撤销核对。
- `intervention_required` 传 `true`/`false` 即写入人工覆盖；传 `null` 恢复自动判断。
- 仅改备注/预期值不改变核对状态。
- 返回 `{ "sample": P0SampleListItem }`。
- 建议核对 UI 文案：“版本正确” / “版本错误或未找到”；对 `needs_review` / `pending_info` 自动显示“需人工干预”；若人工改了书目资料（PATCH edition），自动将该样本 `intervention_required` 置为 true。

`DELETE /api/p0/samples/{id}` → `{ "ok": true }`（仅删除样本关系，不删除书目/任务；用于误扫；已核对样本也可删除，但 UI 需二次确认）。

### 7.5 指标与结论
`P0Metrics`：
```json
{
  "total_samples": 0, "target_total": 50, "mode": "category", "scanned_count": 0, "lookup_done_count": 0, "verified_count": 0,
  "correct_version_count": 0, "correct_version_rate": null,
  "wrong_version_count": 0, "wrong_auto_accepted_count": 0,
  "intervention_count": 0, "intervention_rate": null,
  "avg_cost_cny": null, "total_cost_cny": 0.0, "avg_duration_ms": null,
  "auto_complete_rate": null, "evidence_rate": null, "core_source_rate": null,
  "cover_rate": null, "toc_rate": null,
  "status_distribution": {
    "complete": 0, "needs_review": 0, "pending_info": 0, "not_found": 0,
    "querying": 0, "failed": 0
  },
  "categories_complete": false
}
```
口径：
- `correct_version_rate = correct_version_count / verified_count`（已核对样本）。
- `wrong_version_count = correct_version == false` 的数量；`wrong_auto_accepted_count = correct_version == false 且 auto_filled == true` 的数量（自动写入事实但版本错误）。
- `intervention_rate = intervention_count / verified_count`；`intervention_count` 为已核对样本中 `intervention_required=true` 的数量。
- `total_cost_cny` 为所有样本 `cost_estimate` 之和；`avg_cost_cny = total_cost_cny / scanned_count`（无样本为 null）。
- `avg_duration_ms` 为已出结果样本的平均耗时（有值的样本）。
- `auto_complete_rate = 查询完成样本中 auto_completed 的比例`；`evidence_rate`、`core_source_rate` 以已出结果样本为分母；`cover_rate`、`toc_rate` 以已出结果样本为分母。
- `categories_complete`：category 模式 = 7 类均已核对数量达到各自目标且已核对总数 ≥ 50；shelf 模式 = 当前验证样本数 > 0 且全部样本已核对（`verified_count >= target_total`）；字段名保留兼容。
- `status_distribution`：按样本对应书目的 `info_status`；失败/无任务归入 `failed`；未完成查询归入 `querying`。

`P0Conclusion`：
```json
{
  "eligible": false,
  "status": "in_progress",
  "title": "P0 验证进行中",
  "summary": "已完成 0/50 本核对；完成全部样本后生成采购结论。",
  "criteria": [
    { "key": "correct_version_rate", "label": "正确匹配版本", "target": "≥ 95%", "actual": null, "met": false },
    { "key": "wrong_auto_accepted_count", "label": "自动入库的错误版本", "target": "= 0", "actual": 0, "met": true },
    { "key": "intervention_rate", "label": "人工干预比例", "target": "≤ 10%", "actual": null, "met": false },
    { "key": "avg_cost_cny", "label": "平均单本资料查询费用", "target": "≤ ¥0.10", "actual": null, "met": false }
  ],
  "isbn_api": "undecided",
  "recommendation": "完成全部 50 本样本核对后生成结论。"
}
```
结论规则（严格；`eligible` 由 `categories_complete` 决定，shelf 模式即“A01 全部验证样本已核对”）：
- shelf 模式的 `title` 在 `in_progress` 时为 `"A01 入库验证进行中"`，`summary` 为“已完成 x/N 本核对；请先完成 A01 全部入库样本核对…”；category 模式仍为“P0 验证进行中”/7 类 50 本口径。pass 时 shelf `summary` 明确写“A01 全部入库书籍（N 本）…达到 A01 入库验证全部验收指标”。四项阈值与 `criteria` 结构不变。
- 未满足 `categories_complete`：`status="in_progress"`、`eligible=false`、`isbn_api="undecided"`；不得提前宣告通过。
- 满足 `categories_complete` 且四项验收指标全部达标：
  - `status="pass"`、`eligible=true`、`isbn_api="not_needed"`；
  - 标题：“不需要单独购买 ISBN 接口”；说明 DeepSeek 检索 + 来源核验 + 人工复核方案达到 P0 指标，继续使用当前方案，不采购 ISBN 接口。
- 满足 `categories_complete` 但任一指标未达标：
  - `status="fail"`、`eligible=true`、`isbn_api="optimize_first"`；
  - 标题：“当前未达 P0 验收指标”；说明先优化提示词、来源核验与人工确认流程并复测；若复测仍不达标，再评估备用 ISBN 接口（可先使用免费测试额度），**不立即采购**。
- 四项指标：`correct_version_rate ≥ 0.95`、`wrong_auto_accepted_count == 0`、`intervention_rate ≤ 0.10`、`avg_cost_cny ≤ 0.10`。
- 校验指标不达标时，`criteria[].met=false`，`actual` 返回实际值；`in_progress` 时未计算指标可为 `null`，`met=false`（除已能确定的值）。

### 7.6 导出
- `GET /api/p0/batches/{id}/export.xlsx`：Excel，含“概览”与“样本明细”两个 sheet；覆盖指标、结论、每本样本、成本、耗时、人工核对结果、来源/封面/目录获取情况。文件名 `p0-验证记录-{batch_id}.xlsx`。
- `GET /api/p0/batches/{id}/export.csv`：UTF-8 BOM CSV，样本明细（Excel 可直接打开）。
- 未核对样本也可导出；结论按当前状态标记“进行中”。

## 8. 任务与错误处理约定（实现注意）

- **Worker**：独立进程，从 SQLite 领取 `queued` 任务；`attempts` 达到 `max_attempts=3` 后置 `failed`；退避 5s / 20s。任务完成/失败必须写回 job、edition、lookup_results、p0_samples、ai_usage。
- **检索与冲突口径（P0 校准后）**：
  - `search_api` 默认两段检索：`"<isbn13>"` + `"<isbn13>" 版次`；合并去重，过滤期刊评论/课程清单 PDF/纯书目索引等噪声源，最多采用 8 条真实来源；两段成功请求分别按 ¥0.005 记录，约 ¥0.01/本。
  - 版本相关字段：真正不同的书名、作者、出版社、出版年份、版次、ISBN、套装/分册；未解决冲突 → `needs_review`，冲突字段不自动写入。
  - 描述性差异（装帧、页数、定价、同一出版年份内月份差异、书名丛书前缀/营销词、作者占位/子集超集/角色格式）按来源优先级取信，记录在 `lookup_results.validation_json.resolved_differences`，不进入 `conflicts_json`、不阻断 `complete`。
  - 版次仅在来源明确写出时填写（“版次：1”/“第1版”归一为“第1版”）；印次/轮次/届次不算版次；来源未说明保持 null → 若无其他问题为 `pending_info`，不推断。
- **来源校验硬规则**：
  - Search API 路线：只把真实 Search API 返回的 `results[].url` 作为可引用来源；模型只能返回 `source_index`，由服务端映射 URL，禁止模型自行给 URL 并直接采用。
  - `field_sources` 中的 `source_index` 必须落在有效范围；尽量校验 `quote` 或字段值是否出现在该来源正文中；无效/不可验证的来源应剔除并标记，不可作为“已证实”。
  - 关键字段 `title`、`authors`、`publisher` 没有真实来源 → 不得置为 `complete`，至少 `needs_review`（或 `pending_info`）；模型 `confidence` 不作为状态依据。
  - 模型返回 ISBN 与输入不一致 → 不采纳事实字段，进入 `needs_review`，保留候选/原始输出；原 ISBN 永久不变。
  - `match_status=ambiguous` 时不得将候选内容当作确定事实自动写入；保留候选供人工选择，状态 `needs_review`。
  - 搜索无结果 / 模型 `not_found` → `not_found`，不填事实字段。
- **封面**：从真实来源页（优先出版社/权威书目/正规销售平台）解析封面并下载；仅允许 http/https 公网地址，做 SSRF 防护、大小/MIME/超时限制；失败回退文字封面。不得因封面失败影响资料入库。
- **成本**：每次 Search API 请求、每次模型调用都写 `ai_usage`；价格快照按北京时间峰谷（工作日 9:00–12:00、14:00–18:00 为高峰，其余及周末为空闲；法定节假日可配置）。记录 `usage` 原始 token 数，不手工估数覆盖。Search API 按成功请求 ¥0.005/次。
- **并发**：编辑使用 `version` 乐观锁；worker 回填不得覆盖 `manual_fields`；扫码/复本/层内排序在同一事务中；`client_uuid` 唯一幂等。
- **安全**：密码 Argon2id；登录限流；Cookie 会话；写接口要求 `X-Yijiashu-Request: 1`；API 密钥不落日志/响应；AI 返回文本按不可信内容处理（前端默认转义，禁止 v-html 注入）；外链 `target="_blank" rel="noopener noreferrer"`。
- **审计**：登录、创建书目/实体册、新增复本、编辑、重点、P0 核对/删除、AI 任务、设置变更写 `audit_logs`（至少 actor、action、entity、时间）。
- **时区**：后端按 `Asia/Shanghai` 计算峰谷；存储 UTC；P0 报告时间用北京时间展示。

## 9. 前端路由与视觉基线

- 路由：`/login`、`/`（书库，默认）、`/books/:id`、`/shelves`、`/scan`（支持 `?mode=p0&batch=1&type=...`）、`/p0`、`/me`、`/discover`（V1.1 占位）。
- 移动端底部导航 5 项：书库 / 书架 / 扫码 / 发现 / 我的；扫码为绿色主按钮。桌面 ≥1024px：左侧固定导航 + 内容区（书库 4～5 列，最大内容宽度约 1200px）。
- 视觉 Token、字体、字号、圆角、组件样式直接采用设计方案第 7 章与 `visual/一架书-UI原型.html`；白底、墨黑、松绿（`#09734F`）；绿色面积约 5%；不引入第二套视觉体系。
- 书库默认封面模式；真实封面加载失败/为空用稳定文字封面；封面模式每行 3 本（桌面 4～5 本）；列表行含 38px 小封面、书名、分类/版次、右侧绿色架号/灰状态。
- 首次为空库时显示引导：“书库还没有书，去扫码录入第一本”；P0 验证入口在“我的”中保留，同时在 active P0 未完成时可在书库顶部显示一条轻量提示（可通过设置关闭/完成后自动消失）。
- 扫码页：标题“扫码”、右上“手动输入”；模式三段（连续录入 / 快速查重 / 新增图书）；摄像头区域后置摄像头、中央取景框与绿色扫描线、提示“将书背条形码对准框内”；P0 模式顶部显示“P0 验证扫码”、样本类型选择与进度。
- 扫码技术：优先 `BarcodeDetector`（支持 `ean_13` 时），否则回退 `@zxing/browser`（EAN-13）；本地识别不上传视频流。HTTPS 下请求摄像头权限；拒绝/不可用时显示说明并保留手动输入。识别成功短促提示音 + 轻震（可选）；同一码持续停留只成功一次，离开取景框后才允许再次识别。每个 code 生成 client_uuid；网络错误时提示重试/手动输入（离线队列为 V1.1）。
- 扫码结果反馈：状态依次“已识别 / 查询中 / 已完善 / 待核对 / 待补充 / 未匹配”；不阻塞继续扫码；重复书目弹“已收藏此版本”面板（版次、状态、位置、电子版、其他版本；新增一本复本 / 查看馆藏 / 取消）；本次记录支持撤销上一条；“完成本层”封存并选择下一层。
- P0 页面：进度（x/50）、7 类样本目标与扫码入口、指标卡（正确版本率、错误自动入库、人工干预率、平均费用）、逐本核对列表/弹层、结论区、导出按钮；已核对样本按状态区分。核对弹层应同时展示实物核对所需的 AI 字段（书名、版次、作者、出版社、出版日期、ISBN）、来源链接、冲突/缺项、封面；提供“版本正确 / 版本错误”“需人工干预”开关、备注、预期值（可选）。
- 我的页面：成员信息、三项统计（在架册数 / 重点图书种数 / 已有电子版种数）、P0 验证入口、AI 服务与用量（模型、预算、本月/首次建库已用、API Key 状态、最近任务）、退出登录；成员管理、备份等可先占位。
- 所有界面中的费用均标注“估算”。

## 10. 初始数据与账号

- 账号（开发环境，密码来自 `SEED_MEMBER_PASSWORD`，默认 `test-password-2026`）：
  - `lin` / 小林
  - `zhou` / 小周
  - `chen` / 小陈
- 书库为空（不内置演示书目、ISBN、封面、推荐；不得写死原型数据）。
- 书架：A～E，5 层；层号 A01…E05。
- 分类：设计方案 6.6 的 14 个一级分类及全部二级分类。
- 标签种子：医院评审、数据治理、医疗质量、绩效考核、医保支付。
- 设置：月度预算 ¥10；首次建库预算 ¥100；AI provider deepseek，model deepseek-flash，lookup_mode 默认 `search_api`。
- P0 批次：初始 `V1.0 P0 真实验证`（category，7 类目标合计 50）；当前正式验证使用 `sync_shelf_validation.py` 生成的 `A01 入库验证`（shelf，样本 = A01 全部唯一书目，旧 category 批次归档）。
- `GET /api/meta` 的 `p0.active_batch` 返回当前 active 批次并给出动态 `target_total`、`mode`、`shelf_level_code`（shelf 模式 target_total = 当前验证样本数，不是 50）。

