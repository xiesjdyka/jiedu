# 界渡系统架构（Architecture）

> 对应源码版本：**`v1.3.0`**。本文描述已落地并经隔离回归测试验证的真实工程架构，区分“真相源（Source of Truth）”与“可重建派生视图”，不将远期规划写为已实现能力。

---

## 1. 总体定位与分层设计

界渡位于**本地私人知识域**与**外部 AI 智能域**之间，是一个自包含的本地知识工作区运行时与多 AI 桥梁。整个系统的第一条工程红线是：

> **把“模型的概率判断”与“确定性的存储、权限、坐标、审计和写入规则”彻底分离。**

模型（无论外部 MCP 客户端还是内置管家）负责语义理解、归纳建议与问答推理；数据落盘、游标防漏、版本对比、权限裁决、加密存储与回滚恢复全部由确定性代码严格执行。

```mermaid
flowchart TD
  subgraph EXT["外部智能域 / 交互入口"]
    MCP["MCP AI 客户端<br/>Codex / Claude / Antigravity / Hermes / Cursor / 自定义"]
    UI["无边框桌面壳 (Tauri 1.3.0) + 本地 Web 控制台<br/>127.0.0.1 回环绑定 · 原生拖拽 · 无重启热切工作区"]
    LOCAL_SRC["本机只读聊天来源<br/>JSONL / SQLite / IndexedDB / 本地快照"]
  end

  subgraph GATE["接入与权限门禁层"]
    ADAPTER["协议适配层<br/>mcp_server (3 档位瘦身) / mcp_protocol / claude_extension / web + routes (7 业务模块)"]
    PERM["统一权限裁决引擎 (client_access)<br/>全局 × 客户端身份 × 工具/范围 三级判定 + 审计脱敏"]
    COLLECT["只读采集与官方包导入矩阵<br/>source_adapters (退避唤醒) / codex / hermes / claude / antigravity / attachment_policy / official_export_import"]
  end

  subgraph CORE["三层网状记忆与核心服务层"]
    ONTO["轻量本体编译器 & 条件路由<br/>knowledge_entities.py<br/>实体 · 别名 · 双链 · 03_知识条件路由 · 纯日期闭区间 · superseded_by 置顶"]
    WIKI["活体 Wiki 与分级整理链<br/>knowledge_wiki / organizer / candidate_reorganization / writer_core<br/>24h 冷却 · user/tool 原话门禁 · 章节局部更新 · 低风险可控合流 · 原子撤销"]
    RET["统一检索服务 (retrieval + passage_index + passage_search)<br/>SQLite FTS5 2-gram · 四层作用域 · 延续切块 · 短空壳降权 · MCP 脱敏"]
    ENC["按需向量编码服务 (encoder_service)<br/>BAAI/bge-m3 独立子进程 · 闲置 10 分钟卸载 · 有界退出等待"]
    BUTLER["多协议智能管家与离线 OCR<br/>local_butler / butler_protocols / butler_documents / local_ocr / product_help v2"]
  end

  subgraph STORE["确定性存储层 (任意初始化文件夹)"]
    MD[("正式知识 Markdown<br/>00_系统 / 01_当前状态 / 02_项目 / 03_知识")]
    L0[("原始证据账本 (append-only)<br/>90_原始档案 + CAS 硬链接池 / 50 MiB 冷仓")]
    INBOX[("待确认区<br/>99_收件箱")]
    DOT[("受管运行目录 .jiedu/<br/>workspace.json · index (FTS5+LanceDB) · blobs/cold-blobs · protected · versions")]
  end

  MCP --> ADAPTER
  UI --> ADAPTER
  ADAPTER --> PERM
  LOCAL_SRC --> COLLECT
  COLLECT --> L0

  PERM --> RET
  PERM --> WIKI
  PERM --> BUTLER

  RET --> ONTO
  RET --> ENC
  RET --> MD
  RET --> L0
  RET --> INBOX
  ONTO --> MD
  ONTO -.派生缓存.-> DOT
  WIKI --> MD
  WIKI --> DOT
  BUTLER --> RET
  BUTLER --> WIKI
  ENC -.派生向量索引.-> DOT
```

---

## 2. 真相源与派生视图边界

界渡要求任意普通文件夹经初始化后即可成为可复制、可迁移的独立工作区（身份锚定于 `.jiedu/workspace.json` 中的稳定工作区 ID，而非绝对路径）：

| 类别 | 存储位置 | 性质与迁移规则 |
| :--- | :--- | :--- |
| **正式知识真相源** | `00_系统/`、`01_当前状态/`、`02_项目/`、`03_知识/` | 标准可读 Markdown，Owner 完全掌控，随工作区整包迁移。 |
| **原始证据账本（L0）** | `90_原始档案/<产品家族>/<会话目录>/` 与 `.jiedu/blobs/`、`.jiedu/cold-blobs/` | 只追加（append-only）消息账本、可读 `conversation.md`、CAS 硬链接去重附件池与超过 50 MiB 大文件冷仓（单实体驻留）；永不因提炼或总结覆盖原文。 |
| **待确认收件箱** | `99_收件箱/` | 归属未定或待核实线索，与正式知识检索隔离。 |
| **可选受保护存储** | `.jiedu/protected/` | 用户显式开启密码保护时启用 Argon2id + HKDF + AES-256-GCM 认证加密（AAD 绑定 `workspace_id`，支持 DPAPI 托管、热路径计数缓存与按需休眠自动上锁），未设密码时保持普通明文体验。 |
| **可重建派生数据** | `.jiedu/index/`（`passages-v1.sqlite3` FTS5 + LanceDB）、`.jiedu/cache/`、本体侧车投影 | SQLite FTS5 2-gram 倒排索引、LanceDB 向量索引、全文段落缓存、上下文窗口、轻量本体 JSON 侧车；损坏或换机后均可从 Markdown 与 L0 无损重建。 |
| **本机安装侧数据** | 程序目录与本地控制目录 | 隔离 Python 运行时、向量与 OCR 模型缓存、本机客户端配对密钥、MCP 凭据；不随工作区泄露给第三方。 |

---

## 3. 核心子系统实现详解

### 3.1 Markdown 驱动的轻量本体编译器与权威重定向（Phase 2）

实现文件：`knowledge_bridge/knowledge_entities.py`、`knowledge_bridge/retrieval.py`

界渡不引入重型独立图数据库，而是直接从正式知识层的 Markdown 与 YAML Frontmatter 编译轻量本体图谱：

1. **确定性编译、`03_知识/` 条件路由与纯日期闭区间校验**：无需外部 YAML 解析重依赖（支持块标量与 BOM/行尾注释），零成本提取实体类型（`project` / `tool` / `topic` / `person` / `system` / `daily_item`）、别名列表、目录归属、页面角色（`live_state` / `evolution_log` / `historical_record` / `knowledge`）、双链（`[[wikilink]]`）与语义关系（`uses` / `depends_on` / `part_of` / `replaces` / `superseded_by` / `related_to`）；支持 `03_知识/` 实战方法卡的可选条件字段（`triggers` / `applies_when` / `not_when`，经 `evaluate_document_conditions` 与 `_evaluate_triggers` 评估，严格限定仅对 `03_知识/` 生效）；支持 `valid_from` / `valid_until` 纯日期闭区间校验（`evaluate_validity_window`、`resolve_temporal_status`）准确区分现行、未生效与已过期状态。
2. **严格权威优先级**：`owner_confirmed / owner_instruction (3)` > `declared_frontmatter (2)` > `wikilink (1)`。主人在 `.jiedu/state/knowledge-entities.json` 中显式下达的指令拥有最高优先级，绝不被自动编译覆盖。
3. **实体扩展、条件路由打分、过期权威重定向与界面直跳（`canonical_redirect`）**：
   - 检索正式知识时，先通过 `expand_routing` 对查询和项目名做实体别名归一化、一跳关联路径扩展与条件触发评估；`passage_search.py` 按「触发文档 → 一跳关联文档 → 其余」重排扫描优先级并引入 `fallback_candidates` 与活跃触发卡保底名额修复零词面命中时的召回，对命中 `not_when` 的不适用方法卡显式降权（`0.25x`）并下沉排序；
   - 若命中文档声明了 `superseded_by`（已被更新的文档替代）且非回顾性历史提问（`_RETROSPECTIVE_HISTORY_QUERY_RE`），`RetrievalService` 通过 `_latest_replacement` 沿完整、作用域内且无环的替代链直达最终有效目标页（`live_state`，且跳过 `excluded_by_not_when` 目标），在严格遵守 `excerpt_budget` 剩余预算的前提下计算真实字节/行偏移与 SHA-256 锚点并置顶到结果第 1 位，附带 `canonical_redirect: true` 与 `redirected_from` 溯源字段，防止过时废案误导 AI；
   - 控制台阅读器顶部同步呈现实体别名标签、取代历史入口与关联实体直跳元信息条，「活体百科」视图已浮出至「知识」页顶栏与「资料档案」直接切换。

### 3.2 活体分层 Wiki、Phase 3 准入冷却与分级受控写入链

实现文件：`knowledge_bridge/knowledge_wiki.py`、`knowledge_bridge/organizer.py`、`knowledge_bridge/candidate_reorganization.py`、`knowledge_bridge/continuous_organization.py`、`knowledge_bridge/writer_core.py`、`knowledge_bridge/durable_state.py`、`knowledge_bridge/wiki_reading.py`

1. **活体分层模型**：将知识页拆分为置顶展示的「当前状态（`live_state`）」与按需展开的「演进历史（`evolution_log`）」，支持双目标联动沉淀与同主题原位续并。
2. **整理准入层（原生 24h 活跃冷却 + 极短空壳过滤）**：通过 `_tail_message_rows()`（突破 32 KiB 尾部读取上限，兼容超长尾消息）读取归档消息尾部真实时间戳执行默认 24 小时活跃会话冷却（最高可配 168 小时），防止正在施工中的热聊被抢跑提炼；自动跳过无实质问答的极短子代理空壳，且不隐藏原始对话的搜索与查阅入口；旧档案目录改名后，系统通过内容与身份核验定位新路径续做。
3. **聊天来源 `user` 原话防幻觉硬门禁、项目体检与留白规范**：`organizer.py` 的 `assess_user_evidence_anchor` 结合权威 `messages.jsonl` 与防伪造代码围栏解析识别每条引用的真实角色（`user` / `assistant` / `system` / `tool`，防止未闭合 USER 代码围栏吞并后续 `ASSISTANT` 或 `TOOL` 段落）；聊天来源改写画像、规则、状态或项目决定时须附有效用户原话证据锚点（`03_知识/` 非规范性跨项目实战方法卡豁免），缺失锚点将在低风险自动合流与连续自动整理中强制拦截转人工审核；`prompt_templates.py` 同步要求未拍板或仅 AI 提议事项写入目标页 `## 待确认` 留白、临时限定词（如「暂时 / 仅本次 / 先别执行」）禁止泛化为永久规则，并通过 `project_audit_merge_prompt()` 提供「阶段一全局盘点停顿 → 阶段二单项目定向精洗」两阶段防膨胀提示词。
4. **章节级局部更新、可控低风险合流与硬安全拦截**：
   - `writer_core.py` 支持面向大文档的**章节级局部更新**（突破整文件 128 KiB 重写限制），强化 ATX 标题与 Markdown 代码围栏边界解析（与 `continuous_organization.py` 共用），其 `atomic()` 统一复用 `durable_state.replace_bytes`（12 次 Windows 文件锁退避重试 + `fsync` + `finally` 临时文件清理），引入 `WriterCommitError` 异常上报与 `audit.jsonl` 末尾换行防撕裂保护；
   - 支持按工作区隔离的整理策略（出厂默认关闭，由用户自主开启）：仅对已有项目/知识页的无冲突局部章节补全允许自动合流并写入原子前快照，同时在「最近自动更新」时间轴提供逐行 Diff 查看与防手动覆盖的一键无损撤销；
   - 新建、整改、`00_系统` 核心规则、受保护关键词章节（`人工备注`/`核心规则`/`长期画像`/`人工安排`/`红线`/`禁区`/`历史`）、`evolution_log` 演进历史页、未入索引大文件以及缺少有效 `user` 原话锚点的聊天来源规范/决定建议均继续强制拦截待人工确认。
5. **JSONL 与状态持久化边界加固**：提供 `durable_state.read_jsonl` 基础行迭代函数，避免 `str.splitlines()` 误切 JSON 字符串内部的 Unicode 行分隔符（`U+0085`/`U+2028`/`U+2029`）；所有正式写入与状态更新均采用原子刷盘替换与 `.last-good` 备份保护。

### 3.3 SQLite FTS5 全范围召回、反断章取义切块、混合检索与按需向量生命周期

实现文件：`knowledge_bridge/passage_index.py`、`knowledge_bridge/passage_search.py`、`knowledge_bridge/retrieval.py`、`knowledge_bridge/search_scopes.py`、`knowledge_bridge/redaction.py`、`knowledge_bridge/encoder_service.py`

1. **SQLite FTS5 2-gram 四作用域倒排召回（`passage_index.py`）**：
   - 在 `<ws>/.jiedu/index/passages-v1.sqlite3`（`PRAGMA journal_mode=DELETE` 零 `-wal/-shm` 残留）建立 `fts_formal` / `fts_evidence` / `fts_workspace` / `fts_inbox` 四张独立 `content=''`、`contentless_delete=1` 虚表；采用 `cjk-2gram-latin-v1` 分词器（索引侧 CJK 2-gram + 拉丁版本号拆词；查询侧双引号防注入、保留完整拉丁版本号防 `v1.3.0` 误召、停用词仅降级）；单写者模式由 `watcher.py` 仅入队、`evidence_updates.run()` 消费重建。
   - 索引就绪时突破传统 256 文件线性扫描墙（`recall_candidates` 下推目录/项目过滤召回 Top-64，再由 `passage_search.search()` 实时回源精读磁盘原文计算真实字节坐标），降级/未建索引或存在大量未同步脏文件时退回有界磁盘扫描（`256 文件 / 16 MiB / 3 秒`）并如实汇报 `scan.index` 与 `scan.complete`。
2. **四层显式作用域隔离与短空壳自动降权**：强制显式指定 `formal` / `evidence` / `inbox` / `workspace` 四层范围（`_canonical_evidence_selection` 升级为单次 `os.walk` + O(1) 父路径查找）；无实质对话内容的极短会话空壳在词法/向量/混合 RRF 中统一按 `0.35x` 降权（仅 `>=4` 字符精确命中正文或有效标题时豁免）并标记 `session_shape`。
3. **前提延续切块（`passages()`）与外部 MCP 自动脱敏**：识别未完结标点以及中英文转折/因果延续词将前提、引用与结论锁在同一阅读单元内，原始对话附带相邻窗口（`_window_context`）；整包检索响应实施 `64 KiB` 体积上限与 `candidate_only` 纪律；`redaction.py` 对外部 MCP 检索返回实施幂等敏感凭据脱敏（私钥/Token/Bearer/Cookie/密钥 KV）。
4. **独立按需向量编码子进程**：本地 `BAAI/bge-m3` 编码器由独立子进程托管，仅在真实触发语义检索或索引任务时按需唤醒（检索端最多等待 5 秒冷启动，超时或繁忙时诚实回退并附带 `fallback_reason`），**空闲 10 分钟后自动退出释放内存与显存**，停机时经 `stop(wait_timeout=10.0)` 按进程出生身份有界等待退出。

### 3.4 多端只读自动归档、CAS 附件冷仓护栏与后台退避治理

实现文件：`knowledge_bridge/source_adapters.py`、`knowledge_bridge/attachment_policy.py`、`knowledge_bridge/attachment_integrity.py`、`knowledge_bridge/official_export_import.py`、`knowledge_bridge/codex_source_adapter.py`、`knowledge_bridge/hermes_session_adapter.py`、`knowledge_bridge/claude_source_adapter.py`、`knowledge_bridge/antigravity_source.py`、`knowledge_bridge/cursor_source_adapter.py`、`knowledge_bridge/doubao_session_adapter.py`、`knowledge_bridge/dsh_source_adapter.py`、`knowledge_bridge/four_local_collectors.py`、`knowledge_bridge/local_source_status.py`、`knowledge_bridge/conversation_visibility.py`

1. **只读采集、三大源头深度止血与统一退避唤醒**：
   - 所有来源以只读方式采集并经 `conversation_visibility.py` 剥离思考与工具噪音；**Antigravity** 区分空闲 `immutable=1` 与热 WAL 隔离快照、过滤子代理噪音并打通正文 `@[文件]` 与外链单文件实体归档；**Claude** 通过运行进程参数自动定位本机缓存并抑制心跳写放大；**Codex** 实现跨源 `turn_id` 锚点去重、`commentary` 降权与失效 `delivery:` 终态收敛；**Hermes** 渠道归一化、行级异常隔离且未安装时静默 `source_absent` 零写盘。
   - 7 大采集器统一接入 `source_adapters.py` 指数退避（`10s -> 60s -> 300s`）与条件变量即时唤醒（`collector_wake` / `make_collector_stop_event`），消除关停卡顿与确定性冲突写放大。
2. **独立知识库附件四道安全护栏、CAS 硬链接池、50 MiB 冷仓队列与官方导出包原位补洞**：
   - `attachment_policy.py` 依次实施四道护栏：① 零系统调用拦截 UNC/NT 设备路径 → ② `os.lstat` 不跟随符号链接/重解析点与目录 → ③ `realpath` 复核 + 敏感凭据黑名单（`.key`/`.pem`/`.env`/`.ssh`/浏览器 Cookie 等）→ ④ 默认 `50 MiB` 自动归档上限；
   - 常规可读附件经 `store_blob_verified()` 流式校验落入 `.jiedu/blobs/` CAS 池并以 `os.link` 硬链接投影到 `02_附件/`（同卷零拷贝去重，改名会话由 `session_attachment` 缓存投影）；超过 `50 MiB` 的大文件进入 `.jiedu/queue/large-attachments.json` 待确认队列，由主人确认单实体归档至 `.jiedu/cold-blobs/` 或忽略；
   - `official_export_import.py` 提供 ChatGPT / Claude 官方 `.zip` 包两步安全无损导入（Zip Slip/符号链接/Zip Bomb 防护），并支持 **Claude 官方 `.zip` 对本机已有同 UUID 会话原位附件补洞**。
3. **统一连接三态、透明诊断与按源重试**：将 `MCP 连接验证` 与 `本机聊天与附件自动归档` 解耦，统一输出「已连接 / 仅保存聊天（`local_only`）/ 需处理 / 未连接」，并提供 `local_source_status.py` 结构化诊断、`POST /api/local-sources/{source_id}/retry` 按源重试及一键脱敏复制给 AI 排查。

### 3.5 无重启工作区热切换、多协议管家、安全门禁与 Tauri 1.3.0 原生外壳

实现文件：`knowledge_bridge/workspace_switch.py`、`knowledge_bridge/_lazy_paths.py`、`knowledge_bridge/workspace.py`、`knowledge_bridge/butler_protocols.py`、`knowledge_bridge/butler_documents.py`、`knowledge_bridge/product_help.py`、`knowledge_bridge/mcp_server.py`、`knowledge_bridge/mcp_protocol.py`、`knowledge_bridge/client_access.py`、`knowledge_bridge/protected_storage.py`、`knowledge_bridge/protection_control.py`、`knowledge_bridge/online_update.py`、`knowledge_bridge/update_quiesce.py`、`desktop/`

1. **7 阶段无重启工作区热切换与零路径冻结守卫**：
   - 全仓 21 个原静态路径模块与消费模块已通过 `_lazy_paths.py` 与 `workspace.py` 全部动态化（`tests/test_import_time_paths_guard.py` 三张 AST 允许名单均为 `0`），缓存键统一升级为 `(workspace_id, resolved_root)` 防克隆库串台；
   - `workspace_switch.py`（`WorkspaceSwitchCoordinator`）按 **`VALIDATE -> PREPARE -> DRAIN -> QUIESCE -> COMMIT -> RETIRE -> IDLE`** 7 阶段与严格锁序编排已有工作区免重启热切，与 `online_update.py` 共享 `RuntimeMutationToken` 互斥锁，经 `runtime/workspace-switch.json` 与独立 Watcher 进程完成目录切换握手，COMMIT 窗口返回 `503 workspace_switching`、SSE 推送 `workspace_switching` 断流重连、前端重置全部视图与代际序号实现零串台；冷启动未初始化、新建初始化目录、便携模式、更新期及不可中断写入/索引任务仍按安全契约拦截或走受控重启。
2. **多协议智能管家、文档附件全链路与产品说明单一来源 v2**：
   - `butler_protocols.py` 与 `butler_provider_presets.json` 适配 `openai_chat`、`openai_responses`（`store=false`）、`anthropic_messages`、`gemini_generate_content` 四协议与 7 项官方 API 预设，支持 `low`/`medium`/`high` 思考强度分档与 `_delta` 批量刷盘；
   - `butler_documents.py` 支持 47 种文档（单件 8 MiB、与图片共享每轮 4 件 / 16 MiB，硬拦截 `.env`/`.key`/`.pem` 等敏感文件；PDF 优先本机离线 `local_ocr` 提取、图片绝不自动 OCR；所有文档仅作本轮隔离资料，不自动写入正式知识）；
   - `product_help.py` 升级至单一来源 v2（5 分组 + 28 主题 + 前端 `display` 同源渲染 + 模型精简目录 `model_catalog`），证据文件漂移时保留正文并标记 `drifted` 与复核提醒，并由 CI 强制执行 `product_help --check`。
3. **MCP 工具面瘦身、切库拦截、保护存储优化与隐私防回流**：
   - `mcp_server.py` 支持 `core`（11 项默认）/ `organizer` / `full`（43 项）三档裁剪与 `knowledge_organize` 单入口，`session_status`/`session_end`/`refresh_memory_context`/`wiki/status` 全部闭环鉴权审计；新增 `_check_workspace_bound()` 在工作区热切换后拦截旧 MCP 会话；
   - `protected_storage.py` / `protection_control.py` 采用 Argon2id + HKDF + AES-256-GCM 认证加密、热路径对象计数缓存、单损坏对象容错（`verify_manifests=true`）与无轮询条件变量按需自动上锁；`tests/test_product_help_current.py` 固化加盐 SHA-256 隐私词防回流门禁。
4. **Tauri 2 `1.3.0` 原生无边框桌面外壳与签名热更新**：
   - `desktop/src/main.rs` 取消托盘单击强制最大化（保持上次窗口大小与位置）、实现零外部依赖的原生 Rust 版本校验（消除冷启动 Python 子进程查版本，配 8 项 Rust `cargo test` 单测），并经 `.disable_drag_drop_handler()` 恢复 WebView2 HTML5 拖拽（前端 `workspace-shell.js` `strayDrop()` 兜底全站空白区防误拖跳转）；
   - `online_update.py` + `update_quiesce.py` 执行 Ed25519 签名与哈希核验、协作式排空与安全回退。

---

## 4. 关键代码目录导航

```text
jiedu/
├─ knowledge_bridge/            # 核心后端服务（148 个 Python 模块）
│  ├─ routes/                   # 7 个业务域 HTTP/API 路由子模块（含 __init__.py 共 8 个文件，269 项路由）
│  │  ├─ archives_sources.py    # 原始档案、附件冷仓待确认队列、多端来源状态、按源重试与官方导出包导入接口
│  │  ├─ butler.py              # 智能管家对话、四协议预设、文档附件、SSE 代际推送与工具流接口
│  │  ├─ client_access.py       # 客户端配对、三态连接检查与权限管理接口
│  │  ├─ knowledge_base.py      # 知识浏览、检索、无重启工作区热切换与导入导出接口
│  │  ├─ memory.py              # 核心母档引导、候选治理与会话状态接口
│  │  ├─ protection.py          # 可选认证加密存储、清单健康检查与解锁管理接口
│  │  └─ wiki.py                # 活体 Wiki、24h 冷却策略、项目体检引导、自动合流与撤销接口
│  ├─ web.py                    # 控制台主入口、工作区生命周期装配与兼容符号层
│  ├─ workspace.py / _lazy_paths.py / workspace_switch.py # 运行期工作区指针、PEP 562 懒路径代理与 7 阶段无重启热切协调器
│  ├─ knowledge_entities.py     # Markdown 驱动轻量本体编译器、03_知识条件路由、纯日期闭区间与关系投影
│  ├─ passage_index.py          # SQLite FTS5 2-gram 四作用域全范围倒排召回索引（单写者队列与安全降级）
│  ├─ retrieval.py / redaction.py # 统一检索契约、混合召回、条件过滤、过期权威重定向与外部 MCP 脱敏
│  ├─ passage_search.py         # 反断章取义切块、短空壳 0.35x 降权、一跳/条件保底召回与相邻窗口
│  ├─ search_scopes.py          # formal / evidence / inbox / workspace 作用域隔离与 O(1) 选集缓存
│  ├─ encoder_service.py        # BGE-M3 按需启停独立编码子进程（闲置 10 分钟卸载 + 退出等待）
│  ├─ knowledge_wiki.py         # 活体分层 Wiki、24h 冷却、空壳过滤与低风险合流
│  ├─ organizer.py / writer_core.py # 分页外部整理、user/tool 原话围栏硬门禁、ATX/围栏安全章节更新、Diff 与 Undo
│  ├─ durable_state.py          # 安全 JSONL 行迭代（防 Unicode 分隔符误切）与 Windows 重试原子落盘
│  ├─ session_archive.py / archive_store.py / attachment_policy.py / attachment_integrity.py # L0 只追加档案、四道附件护栏、CAS 硬链接池与 50 MiB 冷仓队列
│  ├─ official_export_import.py # ChatGPT / Claude 官方 .zip 导出包防 Zip Slip/Bomb 导入与 Claude 原位补洞
│  ├─ source_adapters.py & *_adapter.py / local_source_status.py # 12 类 AI 客户端适配、指数退避唤醒、三态状态机与只读诊断
│  ├─ client_access.py / client_pairing.py # 客户端身份、配对事务与三级权限裁决
│  ├─ protected_storage.py / protection_control.py # Argon2id + AES-256-GCM 认证加密、热路径计数缓存与按需自动上锁
│  ├─ local_butler.py / butler_protocols.py / butler_documents.py / butler_tools.py / product_help.py # 多协议智能管家、7 项官方预设、47 种文档附件、_delta 刷盘与产品说明 v2
│  ├─ local_ocr.py / ocr_worker.py # 内存级隔离本地 OCR Worker
│  ├─ online_update.py / update_quiesce.py # Ed25519 签名校验更新、RuntimeMutationToken 互斥与协作式排空
│  └─ mcp_server.py / mcp_protocol.py # MCP 协议端、三档位工具面裁剪、切库拦截与权限审计闭环
├─ desktop/                     # Tauri 2 (Rust) 1.3.0 无边框桌面壳（原生 Rust 版本校验、拖拽恢复与 8 项 cargo test）
├─ static/                      # 6 份源码级双主题样式表、18 份 JS（?v=b4-r9）、热切工作区、冷仓队列与空白区防误跳
├─ memory_compiler/             # 实验性核心母档编译器（已全量脱敏，仅发布算法与 schema）
├─ importers/                   # 历史原始对话迁移与元数据规范化导入器
├─ tests/                       # 163 份隔离自动化回归测试套件 + retrieval_eval.py（纯合成数据，CI 实跑 75 Python + 1 JS + product_help --check + 8 Rust）
└─ docs/                        # 架构、设计哲学、API、权限、逐版变更记录与高清脱敏展示图（docs/assets/）
```

---

## 5. 核心工程不变量与代码/测试验证索引（Verification Map）

下表列出界渡最核心的 14 条工程不变量及其对应的确定性源码入口与隔离回归测试（全部使用纯合成数据运行），便于代码评审者或自动化阅读器直接下钻核验实现细节：

| 失效模式（工程要解决的问题） | 确定性源码实现（模块与关键符号） | 对应隔离回归测试 |
| :--- | :--- | :--- |
| **大库线性扫盘截断 / 极短空壳淹没召回**：无向量时全盘扫盘卡死在 256 文件上限，或零实质对话空壳挤占正常结果 | `knowledge_bridge/passage_index.py`（`FTS_TABLES`、`index_tokens`、`build_fts_query`、`recall_candidates`、`reconcile_scope`）；`knowledge_bridge/passage_search.py`（`_evidence_is_short_shell`、`0.35x` 降权）；`knowledge_bridge/search_scopes.py` | `tests/test_passage_index_fts5.py`<br/>`tests/test_passage_context_integrity.py`<br/>`tests/retrieval_eval.py` |
| **工作区切换前后端串台 / 并发写冲突 / 冻结路径**：切库漏清状态或旧请求覆盖新库，或与热更新并发损坏工作区 | `knowledge_bridge/workspace_switch.py`（`WorkspaceSwitchCoordinator` 7 阶段状态机与 Watcher 握手）；`knowledge_bridge/update_quiesce.py`（`RuntimeMutationToken`）；`knowledge_bridge/_lazy_paths.py`（`lazy_paths`）；`knowledge_bridge/workspace.py`（`switch_runtime_workspace_isolated`、`on_workspace_switch`） | `tests/test_workspace_hot_switch.py`<br/>`tests/test_wo006b_state_isolation.py`<br/>`tests/test_import_time_paths_guard.py` |
| **整理幻觉 / 伪造用户原话**：AI 把单方提议写成主人拍板，或利用未闭合代码围栏将后续 `ASSISTANT`/`TOOL` 段落吞进 `USER` 片段 | `knowledge_bridge/organizer.py`（`_parse_chat_segments`、`assess_user_evidence_anchor`、`evidence_checked`）；`knowledge_bridge/knowledge_wiki.py`（`evaluate_auto_merge_risk`）；`knowledge_bridge/continuous_organization.py` | `tests/test_phase3_wiki_automation.py`<br/>`tests/test_continuous_organization.py`<br/>`tests/test_official_export_import.py`<br/>`tests/test_prompt_templates.py` |
| **过期旧方案污染召回 / 纯日期时效误判**：向量检索命中已作废方案误导当下决策，或存在循环/越界替代链与过期窗口误标 | `knowledge_bridge/knowledge_entities.py`（`KnowledgeEntities.expand_routing`、`evaluate_validity_window`、`resolve_temporal_status`、`BASIS_PRIORITY`）；`knowledge_bridge/retrieval.py`（`_latest_replacement`、`_RETROSPECTIVE_HISTORY_QUERY_RE`、`canonical_redirect`） | `tests/test_phase2_b_line.py`<br/>`tests/test_passage_retrieval.py`<br/>`tests/test_workspace_scope.py` |
| **方法卡误触发 / 零词面命中丢一跳关联**：通用方法卡在不适用场景误召回，或大库中零词面匹配跳过关联文档 | `knowledge_bridge/knowledge_entities.py`（`evaluate_document_conditions`、`_evaluate_triggers`、`parse_frontmatter`）；`knowledge_bridge/passage_search.py`（优先级重排与 `fallback_candidates`）；`knowledge_bridge/retrieval.py` | `tests/test_active_association_routing.py`<br/>`tests/test_phase2_b_line.py` |
| **机械切块断章取义**：固定字数一刀切把否定前提和转折结论切开，或未确认收件箱污染正式检索 | `knowledge_bridge/passage_search.py`（`passages`、`_window_context`、`search`）；`knowledge_bridge/search_scopes.py` | `tests/test_passage_context_integrity.py`<br/>`tests/test_passage_retrieval.py`<br/>`tests/test_workspace_scope.py` |
| **热聊抢跑 & 自动写入误覆盖**：活跃讨论尚未定型就被提炼，或自动落盘越界覆写规则、人工备注、历史演进与后续编辑 | `knowledge_bridge/knowledge_wiki.py`（`DEFAULT_COOLDOWN_HOURS`、`_tail_message_rows`、`_is_short_shell`、`PROTECTED_SECTION_KEYWORDS`）；`knowledge_bridge/writer_core.py`（`Writer`、`replace_section`、`atomic` 复用 `replace_bytes`、`WriterCommitError`、`_audit`） | `tests/test_phase3_wiki_automation.py`<br/>`tests/test_phase1_b_line.py`<br/>`tests/test_knowledge_wiki.py`<br/>`tests/test_provider_writer_production.py` |
| **MCP 工具面膨胀、敏感泄露与切库越权**：平铺低频/受保护工具；外部检索泄露密钥；切库后旧 MCP 会话误读新工作区 | `knowledge_bridge/mcp_server.py`（`visible_tool_names`、`knowledge_organize`、`_check_workspace_bound`、`session_status`/`session_end`/`refresh_memory_context`）；`knowledge_bridge/redaction.py`（`redact_search_result`）；`knowledge_bridge/routes/wiki.py`（`api_external_wiki` 双授权）；`scripts/mcp_stdio.py` | `tests/test_mcp_audit.py`<br/>`tests/test_client_access.py`<br/>`tests/test_workspace_hot_switch.py`<br/>`tests/test_product_help_current.py` |
| **附件误归档敏感文件 / 大文件撑爆工作区 / 重复拷贝**：采集器跟随符号链接/UNC、收走 `.env`/`.key` 或大视频拖垮同步 | `knowledge_bridge/attachment_policy.py`（`inspect_local_attachment_source`、`is_unc_or_device_path`、`is_sensitive_path`、`DEFAULT_MAX_AUTO_ARCHIVE_BYTES`）；`knowledge_bridge/attachment_integrity.py`（`store_blob_verified`、`project_blob_to_session`）；`knowledge_bridge/archive_store.py`（冷仓队列与确认/忽略） | `tests/test_attachment_archive_upgrade.py`<br/>`tests/test_archive_repairs.py` |
| **管家多协议漂移 / 文档附件泄露密钥或污染正式知识**：不同厂商协议思考参数不兼容，或拖拽上传 `.env`/PDF 静默写入知识库 | `knowledge_bridge/butler_protocols.py`（四协议适配、`normalize_effort`）；`knowledge_bridge/butler_documents.py`（`is_secret_filename`、`extract_document_bytes`、`_waterfill_allocations`）；`knowledge_bridge/local_butler.py`（`_delta_buffered`、隔离围栏） | `tests/test_butler_protocols_and_hotpaths.py`<br/>`tests/test_butler_documents_and_product_help_v2.py` |
| **官方导出 `.zip` 安全风险**：外部压缩包夹带路径穿越（Zip Slip）、符号链接或高压缩比炸弹（Zip Bomb） | `knowledge_bridge/official_export_import.py`（`preview_official_export`、`import_official_export`、`_validate_zip_path`、`_check_compression_ratio`、Claude 原位补洞）；`knowledge_bridge/routes/archives_sources.py` | `tests/test_official_export_import.py`<br/>`tests/test_attachment_archive_upgrade.py` |
| **采集单行卡死 / 热 WAL 锁死 / 写放大与轮询耗电**：渠道变更、Antigravity 热 WAL、无效重试与保护层空转拖垮后台 | `knowledge_bridge/source_adapters.py`（`COLLECTOR_BACKOFF_STEPS`、`collector_wake`、`make_collector_stop_event`）；`knowledge_bridge/antigravity_source.py`；`knowledge_bridge/hermes_session_adapter.py`；`knowledge_bridge/protection_control.py`；`knowledge_bridge/protected_storage.py`（`count_objects_fast`、`inspect_objects_status`）；`knowledge_bridge/durable_state.py` | `tests/test_wo006a_collectors_and_protection.py`<br/>`tests/test_hermes_worker_recovery.py`<br/>`tests/test_antigravity_collector.py`<br/>`tests/test_codex_source_adapter.py` |
| **常驻向量模型占满资源 & 停机未退出**：本地 `BAAI/bge-m3` 长期吃光内存/显存，或停机后残留子进程 | `knowledge_bridge/encoder_service.py`（`IDLE_SECONDS = 600`、`serve`、`stop(wait_timeout=10.0)`）；`knowledge_bridge/retrieval.py`（`query_model_status` 与 `fallback_reason` 回退） | `tests/test_encoder_service.py`<br/>`tests/test_butler_protocols_and_hotpaths.py` |
| **桌面壳冷启慢 / 网页误拖跳转 / 热更新或隐私风险**：冷启拉起 Python 查版本、热更未排空、公开仓混入私人词、说明书漂移 | `desktop/src/main.rs`（`read_product_version`、`.disable_drag_drop_handler()`）；`static/workspace-shell.js`（`strayDrop`）；`knowledge_bridge/online_update.py`；`knowledge_bridge/product_help.py`（v2 单一来源 + `--check`）；`scripts/export_source.py` | `desktop/src/main.rs`（8 项 Rust `cargo test`）<br/>`tests/test_online_update.py`<br/>`tests/test_update_quiesce.py`<br/>`tests/test_source_export.py`<br/>`tests/test_product_help_current.py` |
