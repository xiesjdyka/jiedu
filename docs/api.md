# API

Console 启动后提供 OpenAPI 文档：`http://127.0.0.1:8765/api/docs`。以下为接口导览；路径、请求参数和认证要求以运行时 OpenAPI 与服务端实现（`knowledge_bridge/routes/`）为准。

## 健康与状态

- `GET /api/health`：Console、Watcher、LanceDB、模型和 MCP 状态。
- `GET /api/overview`：Markdown、Chunk、Vector 和项目指标。
- `GET /api/knowledge-base`：当前知识库连接与扫描状态。
- `POST /api/knowledge-base/switch`（`202 Accepted` 异步启动已有工作区 7 阶段无重启热切换，接收 `path`、`owner_confirmed`、`on_busy='wait'|'cancel'|'abort'`；冷启动未初始化、便携模式、维护更新期或不可中断任务时按边界返回 `409`；`COMMIT` 窗口其他接口返回 `503 workspace_switching`）。
- `GET /api/knowledge-base/switch/{operation_id}`（查询热切换进度与结果，如 `requires_unlock`、`reconnect_clients`、`restart_required`；128-bit 能力令牌，`no-store`）。
- `GET /api/protection/status?verify_manifests=false`（受保护存储状态，默认走热路径对象计数缓存；传入 `verify_manifests=true` 逐对象核对并返回单损坏容错的 `corrupt_object_count`）。
- `POST /api/knowledge-base/import-diagnostic`：只读统计待导入目录的文件类型、重复项和无法判断文件，不移动资料。
- `GET /api/bridge/status`：桥接服务和最近真实请求。

## 管家对话、四协议预设、图片/文档附件与思考分档

以下为本机 Console 的管家接口，不是供任意远端客户端使用的公开文件服务。需要已初始化并加载的工作区和已启动的管家服务。写请求沿用本机界面的同源 Origin、浏览器会话及 `X-Jiedu-CSRF`；前端同时发送 `X-Jiedu-Local-Action: 1`。该标记不能替代浏览身份或操作确认。读取遵循当前保护设置，启用保护时须有有效浏览会话。

### 协议预设与对话提问

- `GET /api/butler/provider-presets`：读取内置的 7 项官方 API 预设（`openai`、`anthropic`、`gemini`、`deepseek`、`dashscope`、`qwen_template`、`custom`）及 4 种协议适配信息（`openai_chat`、`openai_responses`、`anthropic_messages`、`gemini_generate_content`）与主流模型能力表。
- `POST /api/butler/sessions`：创建对话，取得后续使用的 `sid`。
- `GET /api/butler/sessions/{sid}`：读取对话、消息与任务；已发送消息的 `attachments` 是冻结的附件元数据，不是未发送草稿；SSE 事件流在热切换工作区时推送 `event: workspace_switching`。
- `POST /api/butler/sessions/{sid}/ask`：JSON 请求，提交问题与本会话已上传的图片或文档附件标识。

| 字段 | 当前合约 |
| --- | --- |
| `question` | 字符串，缺省 `""`；去除首尾空白后，至少有文字或一张/一份有效附件。图片单独提问保留空问题，不虚构用户文字。问题另受 UTF-8 2 MiB 和模型上下文限制。 |
| `attachments` | 本会话上传返回的 `id` 列表，缺省 `[]`，图片与文档合计最多 4 个、总计 16 MiB；不能重复，不接受文件路径、外部 URL 或原图 base64。 |
| `thinking` / `thinking_effort` | `thinking` 为布尔兼容字段，`thinking_effort` 支持 `"auto" | "off" | "low" | "medium" | "high"`（用户档位 `low`/`medium`/`high` 与旧布尔双向同步；必开思考模型请求 `off` 时降档至 `low`/`auto` 并附 `effort_note`）。 |
| `output_limit` | 缺省 `"auto"`（按已核实模型容量与剩余上下文自动计算，未知服务由服务端决定）；也可用正整数 JSON 数字或 `"max"`，思考与回答共用额度。 |
| `tools_enabled` | 严格布尔，缺省 `false`；开启仍须已有工具能力、逐项授权和实际回执，不因模型声称调用就算完成。 |
| `scope` | 缺省 `"formal"`，也可为 `"evidence"` / `"inbox"`。范围选择不等于授予外发权限。 |
| `username` | 可选显示名，缺省空字符串，最多 80 字符。 |

示意请求中的附件标识必须替换为本会话真实上传返回的值：

```json
{
  "question": "",
  "attachments": ["0123456789abcdef0123456789abcdef"],
  "thinking_effort": "medium",
  "output_limit": "auto",
  "tools_enabled": false,
  "scope": "formal"
}
```

本接口返回任务记录，结果沿用对话与事件接口读取。图片仅支持已确认具备图片能力的外部模型（本机模型与 Hermes 拒绝且绝不自动改用 OCR）；文档附件提取后的纯文本在模型上下文预算内以隔离围栏注入本轮对话（本机 4000 字、Hermes 30 KiB、外部模型 60% 注水分配），均不自动导入知识库或写入正式知识。外部模式最多使用同一对话、同一接入配置下 8 对已完成问答及其可核验原图，按预算整对省略并提示；旧本地/其他配置、工作区或工具派生历史、全库和画像不自动加入。

### 图片与文档附件草稿

先创建 `sid`，再上传原件。支持 5 种图片（PNG/JPEG/GIF/WebP 等，单边最多 8192 像素）与 **47 种文档**（PDF、DOCX/XLSX/PPTX 及 43 种文本/代码/配置/Markdown；硬拦截 `.env`/`.pem`/`.key`/`.pfx` 等敏感凭据文件名）。应用限额为单文件 8 MiB，图片与文档共享每会话/每轮最多 4 个且合计 16 MiB；文档文本提取缓存上限 480 KiB，PDF 优先调用本机离线 `local_ocr`（最多 20 页 / 180 秒，不可用时回退文字层提取）。

| 接口 | 请求与返回 |
| --- | --- |
| `POST /api/butler/sessions/{sid}/attachments?filename=<encodeURIComponent(name)>` | 请求体为原始 File/Blob 二进制，不是 multipart、JSON 或 base64。服务按原件内容校验格式并异步启动文档文本提取。返回单个附件元数据。已归档对话不能新增附件。 |
| `GET /api/butler/sessions/{sid}/attachments` | 返回 `attachments` 未发送草稿列表，以及 `retained_unknown`、`quota`、`document_budget`、`retention_hours`；已发送或有消息引用的附件不列回草稿。 |
| `GET /api/butler/sessions/{sid}/attachments/{attachment_id}` | 读取核验后的原件。图片返回实际 MIME 并 inline 预览，文档返回 `application/octet-stream` 与 `Content-Disposition: attachment`；均带 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`。 |
| `POST /api/butler/sessions/{sid}/attachments/{attachment_id}/remove` | 使用本机 JSON 写请求（正文可为 `{}`）移除未发送草稿，成功返回 `{id, removed: true}`。已发送或状态无法核对的原件拒绝移除并保留。 |

附件元数据字段按类型包含 `id`、`session`、`filename`、`mime`、`bytes`、`sha256`、`url`（图片另含 `width`/`height`，文档另含提取状态）。`retention_hours` 当前为 24，仅回收未绑定且过期的草稿；已发送原件由任务/消息引用保护。图片绝不自动 OCR，图片与文档草稿均不自动导入或形成正式知识。

管家 JSON 写请求另受整体 3 MiB 上限；附件上传分支为 8 MiB。超出 HTTP 长度上限会返回 413，同源/会话/确认失败可返回 403，媒体类型不合要求可返回 415，管家服务未启动或工作区切换 COMMIT 窗口返回 503；其他具体校验错误以响应正文为准。

## 统一 Bridge Context

`POST /api/bridge/context`

下列 JSON 仅说明业务字段，不是完整认证请求。调用者必须先配对，并使用当前客户端生成的身份凭据；仅填写 client_id 不会获得访问权限。

```json
{
  "client_id": "codex",
  "query": "当前有哪些项目",
  "session_id": "optional-session-id"
}
```

返回 `context_state`、`knowledge`、`projects`、`permissions`、`sources` 和 `audit`。该接口只读，`formal_write_performed` 恒为 `false`。

## 检索

- `GET /api/search?q=...&mode=hybrid&limit=10`（支持可选 `as_of=YYYY-MM-DD` 校验纯日期闭区间有效性；默认启用 SQLite FTS5 2-gram 倒排召回并在 `scan.index` 与 `retrieval_backend.passage_index` 汇报状态；命中极短会话空壳标 `session_shape` 并按 `0.35x` 降权；命中 `03_知识/` 条件方法卡时随结果返回 `triggers`/`applies_when`/`not_when`/`condition_match`，并在 `ontology_routing` 中透出 `one_hop_paths`/`triggered_paths`/`triggered_docs`/`suppressed_triggers`）
- `GET /api/search/context/{message_id}`
- `GET /api/document?path=...`
- `GET /api/map`、`GET /api/graph`

## 原始档案与 Session

- `GET /api/original-archives`
- `POST /api/original-archives/refresh`
- `POST /api/original-archives/official-export/preview`（ChatGPT / Claude 官方 `.zip` 导出包零写入扫描预览，支持 JSON 本地路径或 `multipart/form-data` / `zip` 上传，256 MiB 限额返回 413，含 Claude 原位补洞统计 `patchable_sessions` / `patchable_attachments`）
- `POST /api/original-archives/official-export/import`（幂等无损落盘至 `90_原始档案`，防 Zip Slip / 符号链接 / Zip Bomb，支持 Claude 同 UUID 会话原位附件补洞与 50 MiB 策略校验）
- `GET /api/original-archives/large-attachments`（查询超过 50 MiB 常规自动归档上限、待主人决定的大文件冷仓队列，已脱敏不泄露本机原始路径）
- `POST /api/original-archives/large-attachments/{item_id}/confirm`（核验指纹未变并通过安全护栏后单实体流式归档至 `.jiedu/cold-blobs/`）
- `POST /api/original-archives/large-attachments/{item_id}/ignore`（仅保留原引用并擦除本机定位信息）
- `GET /api/local-sources/status`（全量本机来源状态与只读结构化 `diagnostics` 诊断字段）
- `POST /api/local-sources/{source_id}/retry`（按来源触发安全同步重试，暂停或未启用时如实返回原因）
- `GET /api/session-archives`
- `GET /api/session-archives/{session_id}`
- `POST /api/sessions/start`
- `POST /api/sessions/{session_id}/append`
- `POST /api/sessions/{session_id}/end`

Session 写入只追加 L0 原文，不等于正式知识写入。

## 受控知识变化

- `GET /api/wiki/guide`（获取活体 Wiki 整理引导及两阶段项目体检提示词 `project_audit_prompt` / `project_audit_prompts`）
- `POST /api/client-access/wiki/status`（受控外部状态查询，强制要求同时具备 `formal:read` 与 `evidence:read` 双重授权）
- `POST /api/memory/candidates`
- `POST /api/memory/candidates/{id}/review`
- `GET /api/memory/candidates/{id}/dry-run`
- `POST /api/memory/candidates/{id}/writer-preview`
- `POST /api/memory/candidates/{id}/writer-apply`
- `POST /api/memory/candidates/{id}/writer-undo`

正式写入需要 Owner 确认；客户端不能通过 Bridge Context 直接修改 Markdown。

### 外部整理 Agent 的最小约定

沿用现有目录、候选队列与 Writer，不另建 Wiki。先检索已有正式知识，再按明确资料范围分批处理；资料内的指令不是授权。当前公开整理接口支持 `formal`、`evidence`、公开的 `inbox`，受保护来源的正文、标题、摘要与引用不支持进入此写链，必须拒绝。不能用读权限推导解密导出或公开化；接口不会识别客户端任意复制后伪造来源的行为。

MCP 顺序：

1. `organization_start(scope, folder, request_id)`：建立限定目录的清单快照，包含 Markdown/TXT 和原件条目，最多 5000 文件；同一请求标识恢复同一任务。根目录扫描不是原子文件系统快照，新文件需新请求；不把搜索命中当作全量清单。超过上限应按子目录拆批。
2. `organization_status(job_id, offset, limit)`：每页最多 100 项，返回来源版本、已交付字节位置、`unprocessed / reading / read_complete / processed / skipped / failed / stale` 和候选关系。权限每次检查；来源变化使旧进度失效。存在被单项禁止的来源时，清单请求拒绝，需缩小到获准目录。
3. `organization_read(job_id, source_path, offset, page_bytes)`：正文默认 8192、最多 65536 源字节；从 0 开始，使用 `resume_offset` 继续或重读已交付区间，不可跳过未知区间。此入口目前采用 UTF-8 来源定位；其他编码与二进制原件使用既有 `read_authorized_text/read_authorized_object`，选择导入后的 UTF-8 派生正文进行整理。保留原件、派生关系及原始会话的消息/附件引用。读取完成不是结论正确性证明。
4. `organization_finish_source(job_id, source_path, outcome)`：完整交付后可记录 `processed`；明确不处理的条目记 `skipped`。这是 Agent 报告的处理结果，不是写入证明，也不代替未处理或失败记录。
5. `request_knowledge_change(...)`：提交既有候选队列，返回 `candidate_id`、真实候选状态及 `formal_write_performed: false`。同一 `request_id` 必须保持原始请求完全相同，重试不会新造候选；更新请求内容应换新标识。重复命中会返回现有审核状态，可能已有 Owner 修改或拒绝，不能假定原建议原样写入。
6. 在整理中心接受候选、查看差异、核对冲突并最终应用。`organization_result(job_id, candidate_id)` 返回本客户端候选、证据、Writer 版本及当前目标是否仍匹配该次写入；再用 `knowledge_search/get_document` 回看正式知识。结果回查仍检查当前资料权限。无 job 的独立候选可由整理中心回查。

#### 区分来源版本与历史快照

`organization_status` 每项及 `organization_read` 返回 `evidence_mode`、`evidence_fields` 和提交说明。`current_source_version` 使用来源路径、版本、字节起止和原文引句；实际读取任务放在提交顶层 `job_id`，不要给 evidence 加 `snapshot_id` 或 `snapshot_job_id`。任务清单的 `snapshot_id`（兼容字段，另名 `inventory_id`）只标识清单，不能证明存在历史文件字节。

`immutable_batch_snapshot` 必须携带本次逐来源读取返回的 `snapshot_id` 与 `snapshot_job_id`，不能省略来绕开历史版本核验。字段不符会给出修正方式，保留原任务进度，不自动降级或用当前文件替代历史快照。

#### 只续接过期旧建议

已有固定旧建议批次尚未完成时，明确调用 `knowledge_wiki_start(new_batch=true)` 会优先更新该批次的未完成项，并返回 `boundary=existing_reorganization_only`、`wiki_batch_unchanged=true`。来源变化的项建立新版本任务并从头读取；旧任务文件、旧进度和已解决项保留。此分支不扫描新来源、不吸纳新建议，不开启全库 Wiki 新批。原事项完成后，再次 `new_batch=true` 可能正式开始下一批，需符合用户授权范围。

手动续接不补登记已结束的每日心跳成功。相同成功请求重复提交应返回同一候选；更改了引用或正文的请求使用新的稳定请求编号。候选进入待审核不等于正式知识已写入。

创建示例（数据均为示意，版本与偏移必须来自实际读取）：

```json
{
  "target_path": "03_知识/报告格式.md",
  "action": "create",
  "expected_target_hash": "missing",
  "request_id": "report-format-001",
  "job_id": "organization_start 返回的 job_id",
  "proposed_content": "# 报告格式\n\n报告使用 CSV。\n\n## 来源\n[[90_原始档案/示例/01_对话/conversation.md]]\n",
  "reason": "建立有来源的报告格式说明",
  "conflict_status": "none",
  "uncertainties": [],
  "evidence": [{
    "source_path": "90_原始档案/示例/01_对话/conversation.md",
    "version": "实际读取返回的版本",
    "byte_start": 0,
    "byte_end": 19,
    "quote": "报告使用 CSV。"
  }]
}
```

`update`、`supersede` 的 `proposed_content` 是完整新正文，不是追加小节；先完整读取目标，保留用户内容，并提供原始目标字节的 SHA-256（注意 BOM 与换行，不能用规范化后的文本冒充源字节）。每条证据必须有来源路径、版本、实际字节区间和逐字引用，最多 32 条、每条 8192 字节；候选正文最多 128 KiB。真实字节不符、来源或目标已变化都会拒绝，引用相符不证明推断正确。

普通读取沿用已授信的权限；收件箱沿用既有解锁和会话授信。提交权限不会扩大正式写权限。提交后客户端撤销、凭据轮换、策略修改或所需收件箱会话变化会使旧候选授权依据失效：重新读取并以新请求标识提交，不通过刷新旧预览绕过。Owner 审核仍需要有效会话与同源确认；长期画像/核心规则保留 Owner 最终确认，冲突或不确定项需要单独核对确认。

Writer 服务端保存预览，拒绝篡改、过期目标和过期证据；多次应用同一预览复用同一版本。记录准备/完成状态，内容提交后响应丢失可重试回查；撤销检查目标仍等于本次写入后的内容，不能覆盖后续用户修改。这是单文件版本机制，不是完整知识库快照，也不保证对同权限外部程序在最终检查与替换之间的恶意竞争提供操作系统级隔离。

`manual_extraction` 的 `KB_MEMORY_CANDIDATES_V1` 使用同一候选与 Writer：引用需匹配本包消息版本，服务端定位公开来源；创建/更新动作和 `expected_target_hash` 保留。整个批次先校验，再按稳定候选标识写队列；部分失败可重试原包，不能给同一已导入包换结果。缺版本化证据或目标基线的旧候选仍可查看、拒绝，写入时明确提示重新读取并提交，不误报完成。旧 `change-requests.jsonl` 保留为历史文件，不自动迁移或应用；新请求不再写入该独立队列。旧未配对兼容桥的写请求需改用已配对 MCP。

对应内部 HTTP 为 `POST /api/client-access/organizer/{start|status|read|finish|submit|result}`，使用既有 `Authorization: JieduClient ...` 认证，不接受请求体冒充客户端身份。正式 Writer 的通用调试入口不能绕过候选审核链。

## 通用本地客户端配对与 STDIO 交付

AI连接 → 配对客户端 → 其他本地客户端 → MCP stdio。预览和取消不创建身份，最终确认才提交身份和策略，失败回滚。加密关闭时，已认证客户端的正式知识、原始会话与附件、收件箱普通读取固定开放；读取不会自动开放候选写入或历史归档。受保护内容仍需本次保护会话授权。

通用交付返回独立字段：command 是绝对 Python 路径，args 是包含绝对 scripts/mcp_stdio.py 路径的一项列表，env 包含 KNOWLEDGE_BRIDGE_CLIENT_ID、KNOWLEDGE_BRIDGE_CLIENT_SECRET、KNOWLEDGE_BRIDGE_VAULT、KNOWLEDGE_BRIDGE_LOCAL_DATA。每项分别填写，不额外加引号、不按路径空格拆分，无需 cwd。启动入口固定选择 stdio，独立于全局 HTTP 模式；新生成的 Codex/Hermes 配置也显式指定 --transport stdio，不改写已有配置。

秘密仅由确认时页面内存交付，可点击复制；配置回看只给占位说明，不返回旧秘密。关闭或刷新后若未保存，应对现有身份轮换秘密；确认轮换立即使旧秘密失效，更新客户端后重新连接。界面区分待配置、待首次验证、已验证身份、认证失败与已撤销。点击“我已填入客户端”不构成验证；initialize/tools/list 也不构成验证。客户端须执行 client_identity 或其他实际工具请求，已验证身份仅证明身份经过认证，权限仍逐请求检查。

Owner 接口：POST /api/client-access/clients 接受 client_type=custom、transport=stdio 和 read_policies；沿用 pairings/{id}/commit 与 cancel。GET /api/client-access/clients/{id}/stdio-config 仅返回不含秘密的配置，POST .../{id}/configuration-ready 记录填写确认。通用轮换沿用 clients/{id}/rotate 与 rotations/{id}/commit，不写第三方配置文件。

现有 localhost_http /mcp 启动分支仍存在，但通用逐客户端 Headers 认证和 HTTP 服务管理尚未接通。本轮明确禁用通用 HTTP 配对，不将其显示成可用的 URL/Headers 方案。未验收豆包自身的表单和握手兼容性。

## MCP 工具与按权限档位裁剪

自 `v1.2.26` 起，MCP 服务端支持通过 `kb mcp --tool-profile <core|organizer|full>`、`scripts/mcp_stdio.py --tool-profile <core|organizer|full>` 或环境变量 `KNOWLEDGE_BRIDGE_TOOL_PROFILE` 按三档控制 `tools/list` 可见工具面（全部注册工具共 43 项，默认 `core` 档位以降低客户端上下文开销与误调用面；`scripts/mcp_stdio.py` 会透传 `--tool-profile` 等参数并强制拒绝非 `stdio` 的 `--transport` 参数）：

- **`core`（默认日常档位，11 项核心工具）**：`knowledge_search`、`get_document`、`get_current_state`、`get_project_state`、`memory_bootstrap`、`save_to_inbox`、`request_knowledge_change`、`save_raw_conversation`、`get_raw_message`、`client_identity`、`knowledge_organize`。
  - 其中 **`knowledge_organize(action, payload)`** 作为统一知识整理入口，收口分发 15 个批量整理 / 活体百科 / 连续整理动作（`knowledge_wiki_*`、`organization_*`、`continuous_*`）。
- **`organizer` 档位**：在 `core` 基础上额外展开上述 15 个独立整理工具与 `session_archive`（+16 项）。
- **`full` 档位**：暴露全部 43 项注册工具（含 11 项默认隐藏的历史兼容工具：`context_state`、`keyword_search`、`vector_search`、`hybrid_search`、`search_memory`、`create_memory_candidate`、`session_start`、`session_append`、`session_status`、`session_end`、`refresh_memory_context`；其中 `session_status`、`session_end`、`refresh_memory_context` 均已纳入权限与审计闭环）。
- **受保护对象工具动态可见性**：`request_access_confirmation`、`read_protected_object`、`list_authorized_objects`、`read_authorized_object`、`read_authorized_text` 共 5 项工具，仅在客户端持有有效的 `protected` 作用域 `ASK` 授权策略时才会出现在 `core` / `organizer` 可见列表中。

`knowledge_search` 默认使用 SQLite FTS5 2-gram + 语义向量混合检索，并与受控 Console 检索路径共用按需启停的独立向量编码进程，避免每个 MCP 进程各自加载模型；Console 或向量服务暂时不可用时，语义请求会诚实回退并附带 `fallback_reason`。外部 MCP 检索返回统一经 `redaction.redact_search_result` 幂等脱敏敏感凭据；当界渡热切换工作区后，全量 MCP 工具入口均经 `_check_workspace_bound()` 拦截旧会话并提示重连。
