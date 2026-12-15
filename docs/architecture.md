# 界渡系统架构（Architecture）

> 对应源码版本：**`v1.2.28`**。本文描述已落地并经隔离回归测试验证的真实工程架构，区分“真相源（Source of Truth）”与“可重建派生视图”，不将远期规划写为已实现能力。

---

## 1. 总体定位与分层设计

界渡位于**本地私人知识域**与**外部 AI 智能域**之间，是一个自包含的本地知识工作区运行时与多 AI 桥梁。整个系统的第一条工程红线是：

> **把“模型的概率判断”与“确定性的存储、权限、坐标、审计和写入规则”彻底分离。**

模型（无论外部 MCP 客户端还是内置管家）负责语义理解、归纳建议与问答推理；数据落盘、游标防漏、版本对比、权限裁决、加密存储与回滚恢复全部由确定性代码严格执行。

```mermaid
flowchart TD
  subgraph EXT["外部智能域 / 交互入口"]
    MCP["MCP AI 客户端<br/>Codex / Claude / Antigravity / Hermes / Cursor / 自定义"]
    UI["无边框桌面壳 (Tauri) + 本地 Web 控制台<br/>127.0.0.1 回环绑定"]
    LOCAL_SRC["本机只读聊天来源<br/>JSONL / SQLite / IndexedDB / 本地快照"]
  end

  subgraph GATE["接入与权限门禁层"]
    ADAPTER["协议适配层<br/>mcp_server (3 档位瘦身) / mcp_protocol / claude_extension / web + routes (7 业务模块)"]
    PERM["统一权限裁决引擎 (client_access)<br/>全局 × 客户端身份 × 工具/范围 三级判定 + 审计脱敏"]
    COLLECT["只读采集与官方包导入矩阵<br/>source_adapters / codex / hermes / claude / antigravity / cursor / doubao / official_export_import"]
  end

  subgraph CORE["三层网状记忆与核心服务层"]
    ONTO["轻量本体编译器 & 条件路由<br/>knowledge_entities.py<br/>实体 · 别名 · 双链 · 03_知识条件路由 · superseded_by 自动置顶"]
    WIKI["活体 Wiki 与分级整理链<br/>knowledge_wiki / organizer / candidate_reorganization / writer_core<br/>24h 冷却 · user 原话门禁 · 章节局部更新 · 低风险可控合流 · 原子撤销"]
    RET["统一检索服务 (retrieval + passage_search)<br/>四层作用域隔离 · 前提延续切块 · 相邻窗口 · 64 KiB 预算"]
    ENC["按需向量编码服务 (encoder_service)<br/>BAAI/bge-m3 独立子进程 · 闲置 10 分钟自动卸载"]
    BUTLER["智能管家与离线 OCR<br/>local_butler / butler_tools / local_ocr / ocr_worker"]
  end

  subgraph STORE["确定性存储层 (任意初始化文件夹)"]
    MD[("正式知识 Markdown<br/>00_系统 / 01_当前状态 / 02_项目 / 03_知识")]
    L0[("原始证据账本 (append-only)<br/>90_原始档案 + SHA-256 附件")]
    INBOX[("待确认区<br/>99_收件箱")]
    DOT[("受管运行目录 .jiedu/<br/>workspace.json · index · state · protected · audit · versions")]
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
| **原始证据账本（L0）** | `90_原始档案/<产品家族>/<会话目录>/` | 只追加（append-only）消息账本、可读 `conversation.md` 与 SHA-256 内容寻址 `02_附件/`；永不因提炼或总结覆盖原文。 |
| **待确认收件箱** | `99_收件箱/` | 归属未定或待核实线索，与正式知识检索隔离。 |
| **可选受保护存储** | `.jiedu/protected/` | 用户显式开启密码保护时启用真实认证加密与完整性校验（支持 Windows DPAPI 托管与恢复材料），未设密码时保持普通明文体验。 |
| **可重建派生数据** | `.jiedu/index/`、`.jiedu/cache/`、本体侧车投影 | LanceDB 向量索引、全文段落缓存、上下文窗口、轻量本体 JSON 侧车；损坏或换机后均可从 Markdown 与 L0 无损重建。 |
| **本机安装侧数据** | 程序目录与本地控制目录 | 隔离 Python 运行时、向量与 OCR 模型缓存、本机客户端配对密钥、MCP 凭据；不随工作区泄露给第三方。 |

---

## 3. 核心子系统实现详解

### 3.1 Markdown 驱动的轻量本体编译器与权威重定向（Phase 2）

实现文件：`knowledge_bridge/knowledge_entities.py`、`knowledge_bridge/retrieval.py`

界渡不引入重型独立图数据库，而是直接从正式知识层的 Markdown 与 YAML Frontmatter 编译轻量本体图谱：

1. **确定性编译与 `03_知识/` 条件路由**：无需外部 YAML 解析重依赖，零成本提取实体类型（`project` / `tool` / `topic` / `person` / `system` / `daily_item`）、别名列表、目录归属、页面角色（`live_state` / `evolution_log` / `historical_record` / `knowledge`）、双链（`[[wikilink]]`）与语义关系（`uses` / `depends_on` / `part_of` / `replaces` / `superseded_by` / `related_to`）；同时支持 `03_知识/` 实战方法卡的可选条件字段（`triggers` / `applies_when` / `not_when`，经 `evaluate_document_conditions` 与 `_evaluate_triggers` 评估，严格限定仅对 `03_知识/` 生效以防污染系统规则与项目页）。
2. **严格权威优先级**：`owner_confirmed / owner_instruction (3)` > `declared_frontmatter (2)` > `wikilink (1)`。主人在 `.jiedu/state/knowledge-entities.json` 中显式下达的指令拥有最高优先级，绝不被自动编译覆盖。
3. **实体扩展、条件路由打分、过期权威重定向与界面直跳（`canonical_redirect`）**：
   - 检索正式知识时，先通过 `expand_routing` 对查询和项目名做实体别名归一化、一跳关联路径扩展与条件触发评估；`passage_search.py` 按「触发文档 → 一跳关联文档 → 其余」重排扫描优先级并引入 `fallback_candidates` 修复零词面命中时的一跳/条件召回，对命中 `not_when` 的不适用方法卡显式降权并下沉排序；
   - 若命中文档声明了 `superseded_by`（已被更新的文档替代），`RetrievalService` 通过 `_latest_replacement` 沿完整、作用域内且无环的替代链直达最终有效目标页（`live_state`，且跳过 `excluded_by_not_when` 目标），在严格遵守 `excerpt_budget` 剩余预算的前提下计算真实字节/行偏移与 SHA-256 锚点并置顶到结果第 1 位，附带 `canonical_redirect: true` 与 `redirected_from` 溯源字段，防止过时废案误导 AI；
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

### 3.3 反断章取义切块、混合检索与按需向量生命周期

实现文件：`knowledge_bridge/passage_search.py`、`knowledge_bridge/retrieval.py`、`knowledge_bridge/search_scopes.py`、`knowledge_bridge/encoder_service.py`

1. **四层显式作用域隔离**：检索契约强制显式指定作用域——`formal`（正式知识，默认）、`evidence`（原始对话与导入证据，仅显式查历史时启用）、`inbox`（收件箱）、`workspace`（普通本机 Markdown），杜绝原始闲聊与未确认草稿污染正式知识。
2. **前提延续切块（`passages()`）**：不同于固定字符窗口的机械截断，界渡识别未完结标点以及中文/英文转折与因果延续词（`才/就/否则/那么/但/然而/因此/所以/除非/并不/而不/而是/then/otherwise/but/unless`），将前提、引用与结论锁在同一阅读单元内，避免把否定前提拦腰切掉。
3. **相邻上下文窗口与硬预算**：原始对话按稳定 `message_id` 聚合，返回命中消息前后相邻窗口（`_window_context`）；整包检索响应实施 `64 KiB` 序列化体积上限与分项字符预算保护，并明确标记 `support.status = "candidate_only"`，引导调用方通过 `get_document(source_path, chunk_id)` 按版本锚点翻阅原文。
4. **独立按需向量编码子进程**：本地 `BAAI/bge-m3` 编码器由独立子进程托管，仅在真实触发语义检索或索引任务时按需唤醒（检索端最多等待 5 秒冷启动，超时或繁忙时诚实回退至有界关键词段落检索并附带 `fallback_reason`），**空闲 10 分钟后子进程自动退出释放内存与显存**。

### 3.4 多端只读自动归档（聊天 + 附件）与三态连接真值模型

实现文件：`knowledge_bridge/source_adapters.py`、`knowledge_bridge/codex_source_adapter.py`、`knowledge_bridge/hermes_session_adapter.py`、`knowledge_bridge/claude_source_adapter.py`、`knowledge_bridge/antigravity_source.py`、`knowledge_bridge/cursor_source_adapter.py`、`knowledge_bridge/doubao_session_adapter.py`、`knowledge_bridge/dsh_source_adapter.py`、`knowledge_bridge/four_local_collectors.py`、`knowledge_bridge/official_export_import.py`、`knowledge_bridge/local_source_status.py`、`knowledge_bridge/attachment_integrity.py`、`knowledge_bridge/conversation_visibility.py`

1. **只读采集、行级隔离与噪音剥离**：所有来源适配器以只读方式读取源端文件/SQLite/IndexedDB 快照，通过结构化分类器（`conversation_visibility.py`）过滤内部隐藏思考、工具执行载荷和协议注入包装，只保留用户发言、AI 最终可见答复与正文代码例；Hermes 采集器对渠道名变更做稳定归一化并对单行异常实施行级隔离，杜绝单行冲突卡死整条同步链。
2. **幂等账本、聊天/附件一体归档与官方导出包无损导入**：每条消息带稳定身份与去重哈希，采用游标记录采集水位实现断线续采；对源端可读附件原件（如 Codex / Hermes 完整附件、Antigravity / WorkBuddy 本地用户图片、DSH 显式引用附件，以及通用 MCP 主动提交的附件），严格按消息明确引用复制到 `02_附件/` 并按 SHA-256 内容寻址去重，会话目录改名后通过 `attachment_integrity.session_attachment` 带缓存校验实时投影路径而不改写历史账本。对于网页端全量历史，`official_export_import.py` 提供 ChatGPT / Claude 官方导出 `.zip` 包的两步安全无损导入（`POST /api/original-archives/official-export/{preview|import}`，内置 Zip Slip、符号链接、条目数/解压体积/压缩比 Zip Bomb 防护，幂等落盘至 `90_原始档案` 并归档包内附件）。
3. **统一连接三态、透明诊断与按源重试**：将 `MCP 连接验证` 与 `本机聊天与附件自动归档` 解耦，在首页、连接 AI 与故障排查页统一输出「已连接 / 仅保存聊天（`local_only`）/ 需处理 / 未连接」，局部非致命提示不误伤正常在线的 MCP 连接；`local_source_status.py` 输出各来源结构化只读诊断字段，`POST /api/local-sources/{source_id}/retry` 支持按源安全重试，故障排查页提供「AI 连接 / 聊天自动保存」拆分诊断、真实 `last_error` 与一键脱敏复制给 AI 排查。

### 3.5 安全门禁、路径动态化底座、桌面外壳与签名热更新

实现文件：`knowledge_bridge/mcp_server.py`、`knowledge_bridge/mcp_protocol.py`、`knowledge_bridge/client_access.py`、`knowledge_bridge/protected_storage.py`、`knowledge_bridge/_lazy_paths.py`、`knowledge_bridge/workspace.py`、`knowledge_bridge/product_help.py`、`knowledge_bridge/online_update.py`、`knowledge_bridge/update_quiesce.py`、`desktop/`

1. **MCP 工具面按权限档位瘦身与全量审计闭环**：`mcp_server.py` 与 `mcp_protocol.py` 支持通过 `kb mcp --tool-profile`、`scripts/mcp_stdio.py --tool-profile`（强制拒绝非 `stdio` `--transport`）或 `KNOWLEDGE_BRIDGE_TOOL_PROFILE` 按 `core`（默认）/ `organizer` / `full` 三档裁剪暴露工具面——默认 `core` 档位仅展示 11 个核心日常工具，将 15 个批量整理动作收口为单一入口 `knowledge_organize(action, payload)`；5 个受保护对象工具仅在客户端持有有效 `protected` 作用域 `ASK` 授权策略时动态可见；`session_status`、`session_end`、`refresh_memory_context` 与 `POST /api/client-access/wiki/status`（强制 `formal:read` + `evidence:read` 双授权）全部纳入权限校验与审计闭环。
2. **运行期工作区路径动态化与 AST 零冻结守卫**：`workspace.py` 与 `_lazy_paths.py`（PEP 562 兼容 mock 代理）将全仓 21 个原静态路径模块与 3 个消费模块全部改为运行期动态解析并接入 `on_workspace_switch` 缓存失效钩子，`tests/test_import_time_paths_guard.py` 中三张导入期路径冻结 AST 允许名单全部清零（`{}`）。该底座已就绪，当前 Console 生产切换工作区流程仍保持显式受控重启（`409 workspace_restart_required`）以确保用户交互边界清晰。
3. **本机回环、Prompt Injection 防护与隐私防回流**：Console 与本地网关固定绑定 `127.0.0.1`，禁止公网暴露；知识库普通文本始终作为不可信外部数据返回；`tests/test_product_help_current.py` 内置不可逆加盐 SHA-256 隐私词防回流守卫，同时 `product_help.py` 为内置管家的 28 项说明书执行 CRLF/LF 无关的源码哈希新鲜度核验。
4. **Tauri 原生无边框桌面外壳**：Windows 10/11 兼容一体化深浅自适应标题栏、托盘驻留、启动页平滑衔接、融入主壳体的智能管家界面，以及后台服务进程所有权核验（`process_runtime.py`，结合进程出生时间、可执行路径与启动令牌防止误接管无关 PID）。
5. **Ed25519 签名热更新与协作式排空**：程序更新包强制验证 Ed25519 密码学签名与文件哈希；升级前通过 `update_quiesce.py` 暂停接收新任务、优雅排空在途 HTTP/MCP/编码器作业并保留独立回退快照，确保升级中断也不损坏用户工作区。

---

## 4. 关键代码目录导航

```text
jiedu/
├─ knowledge_bridge/            # 核心后端服务（143 个 Python 模块）
│  ├─ routes/                   # 7 个业务域 HTTP/API 路由子模块（含 __init__.py 共 8 个文件，263 项路由）
│  │  ├─ archives_sources.py    # 原始档案浏览、附件、多端来源状态、按源重试与官方导出包导入接口
│  │  ├─ butler.py              # 智能管家对话、模型配置与工具流接口
│  │  ├─ client_access.py       # 客户端配对、三态连接检查与权限管理接口
│  │  ├─ knowledge_base.py      # 知识浏览、检索与导入导出接口
│  │  ├─ memory.py              # 核心母档引导、候选治理与会话状态接口
│  │  ├─ protection.py          # 可选认证加密存储与解锁管理接口
│  │  └─ wiki.py                # 活体 Wiki、24h 冷却策略、项目体检引导、自动合流与撤销接口
│  ├─ web.py                    # 控制台主入口与兼容符号装配层
│  ├─ workspace.py / _lazy_paths.py # 运行期工作区指针、ContextVar 隔离与 PEP 562 懒路径代理
│  ├─ knowledge_entities.py     # Markdown 驱动轻量本体编译器、03_知识条件路由与关系投影
│  ├─ retrieval.py              # 统一检索契约、混合召回、条件过滤与过期权威重定向
│  ├─ passage_search.py         # 反断章取义切块、一跳/条件保底召回、消息窗口与有界段落搜索
│  ├─ search_scopes.py          # formal / evidence / inbox / workspace 作用域隔离
│  ├─ encoder_service.py        # BGE-M3 按需启停独立编码子进程
│  ├─ knowledge_wiki.py         # 活体分层 Wiki、24h 冷却、空壳过滤与低风险合流
│  ├─ organizer.py / writer_core.py # 分页外部整理、user/tool 原话围栏硬门禁、ATX/围栏安全章节更新、Diff 与 Undo
│  ├─ durable_state.py          # 安全 JSONL 行迭代（防 Unicode 分隔符误切）与 Windows 重试原子落盘
│  ├─ session_archive.py / archive_store.py / attachment_integrity.py # L0 只追加原始归档、SHA-256 附件存储与改名投影
│  ├─ official_export_import.py # ChatGPT / Claude 官方 .zip 导出包防 Zip Slip/Bomb 两步无损导入
│  ├─ source_adapters.py & *_adapter.py / local_source_status.py # 10+ 本机 AI 客户端只读采集、三态状态机与只读诊断
│  ├─ client_access.py / client_pairing.py # 客户端身份、配对事务与三级权限裁决
│  ├─ protected_storage.py / protection_control.py # 可选认证加密受控存储与 DPAPI
│  ├─ local_butler.py / butler_tools.py / product_help.py # 主壳体智能管家、确定性工具调度与 28 项哈希自检说明书
│  ├─ local_ocr.py / ocr_worker.py # 内存级隔离本地 OCR Worker
│  ├─ online_update.py / update_quiesce.py # Ed25519 签名校验更新与协作式排空
│  └─ mcp_server.py / mcp_protocol.py # MCP 协议端、三档位工具面裁剪、knowledge_organize 单入口与权限审计闭环
├─ desktop/                     # Tauri (Rust) 无边框桌面外壳与安装包构建脚本
├─ static/                      # 6 份源码级双主题样式表、18 份 JS、管家主壳体融合、知识页百科切换与透明诊断
├─ memory_compiler/             # 实验性核心母档编译器（已全量脱敏，仅发布算法与 schema）
├─ importers/                   # 历史原始对话迁移与元数据规范化导入器
├─ tests/                       # 156 份隔离自动化回归测试套件（纯合成数据，CI 实跑 56 Python + 1 JS）
└─ docs/                        # 架构、设计哲学、API、权限、逐版变更记录与高清脱敏展示图（docs/assets/）
```

---

## 5. 核心工程不变量与代码/测试验证索引（Verification Map）

下表列出界渡最核心的 11 条工程不变量及其对应的确定性源码入口与隔离回归测试（全部使用纯合成数据运行），便于代码评审者或自动化阅读器直接下钻核验实现细节：

| 失效模式（工程要解决的问题） | 确定性源码实现（模块与关键符号） | 对应隔离回归测试 |
| :--- | :--- | :--- |
| **整理幻觉 / 伪造用户原话**：AI 把单方提议写成主人拍板，或利用未闭合代码围栏将后续 `ASSISTANT`/`TOOL` 段落吞进 `USER` 片段 | `knowledge_bridge/organizer.py`（`_parse_chat_segments`、`assess_user_evidence_anchor`、`evidence_checked`）；`knowledge_bridge/knowledge_wiki.py`（`evaluate_auto_merge_risk`）；`knowledge_bridge/continuous_organization.py` | `tests/test_phase3_wiki_automation.py`<br/>`tests/test_continuous_organization.py`<br/>`tests/test_official_export_import.py`<br/>`tests/test_prompt_templates.py` |
| **过期旧方案污染召回**：向量检索命中已作废方案误导当下决策，或存在循环/越界替代链 | `knowledge_bridge/knowledge_entities.py`（`KnowledgeEntities.expand_routing`、`resolve`、`BASIS_PRIORITY`）；`knowledge_bridge/retrieval.py`（`_latest_replacement`、`RetrievalService`、`canonical_redirect`） | `tests/test_phase2_b_line.py`<br/>`tests/test_workspace_scope.py` |
| **方法卡误触发 / 零词面命中丢一跳关联**：通用方法卡在不适用场景误召回，或大库中零词面匹配跳过关联文档 | `knowledge_bridge/knowledge_entities.py`（`evaluate_document_conditions`、`_evaluate_triggers`、`parse_frontmatter`）；`knowledge_bridge/passage_search.py`（优先级重排与 `fallback_candidates`）；`knowledge_bridge/retrieval.py` | `tests/test_active_association_routing.py`<br/>`tests/test_phase2_b_line.py` |
| **机械切块断章取义**：固定字数一刀切把否定前提和转折结论切开，或未确认收件箱污染正式检索 | `knowledge_bridge/passage_search.py`（`passages`、`_window_context`、`search`）；`knowledge_bridge/search_scopes.py` | `tests/test_passage_context_integrity.py`<br/>`tests/test_passage_retrieval.py`<br/>`tests/test_workspace_scope.py` |
| **热聊抢跑 & 自动写入误覆盖**：活跃讨论尚未定型就被提炼，或自动落盘越界覆写规则、人工备注、历史演进与后续编辑 | `knowledge_bridge/knowledge_wiki.py`（`DEFAULT_COOLDOWN_HOURS`、`_tail_message_rows`、`_is_short_shell`、`PROTECTED_SECTION_KEYWORDS`）；`knowledge_bridge/writer_core.py`（`Writer`、`replace_section`、`atomic` 复用 `replace_bytes`、`WriterCommitError`、`_audit`） | `tests/test_phase3_wiki_automation.py`<br/>`tests/test_phase1_b_line.py`<br/>`tests/test_knowledge_wiki.py`<br/>`tests/test_provider_writer_production.py` |
| **MCP 工具面膨胀 & 越权/审计缺口**：平铺低频/受保护工具挤占上下文；遗留会话工具或 `wiki/status` 绕过权限与审计 | `knowledge_bridge/mcp_server.py`（`visible_tool_names`、`CORE_VISIBLE_TOOLS`、`knowledge_organize`、`client_has_protected_allow`、`session_status`/`session_end`/`refresh_memory_context`）；`knowledge_bridge/routes/wiki.py`（`api_external_wiki` 双授权）；`scripts/mcp_stdio.py`（`_reject_non_stdio_transport`） | `tests/test_mcp_audit.py`<br/>`tests/test_client_access.py`<br/>`tests/test_product_help_current.py` |
| **官方导出 `.zip` 安全风险**：外部压缩包夹带路径穿越（Zip Slip）、符号链接或高压缩比炸弹（Zip Bomb） | `knowledge_bridge/official_export_import.py`（`preview_official_export`、`import_official_export`、`_validate_zip_path`、`_check_compression_ratio`、`ZipLimits`）；`knowledge_bridge/routes/archives_sources.py` | `tests/test_official_export_import.py` |
| **采集单行卡死 / 改名附件失联 / JSONL 误切**：渠道名变更阻断同步、改名会话旧路径失效、Unicode 分隔符误切 JSONL | `knowledge_bridge/hermes_session_adapter.py`（`sync_once`、`_accept_row`）；`knowledge_bridge/attachment_integrity.py`（`session_attachment`、`store_verified`）；`knowledge_bridge/durable_state.py`（`read_jsonl`、`replace_bytes`）；`knowledge_bridge/local_source_status.py` | `tests/test_hermes_worker_recovery.py`<br/>`tests/test_archive_repairs.py`<br/>`tests/test_codex_source_adapter.py`<br/>`tests/test_archive_title_sync.py` |
| **导入期静态路径冻结阻碍多工作区切换**：模块在 `import` 时把路径写死为常量，导致运行期指针或测试隔离失效 | `knowledge_bridge/_lazy_paths.py`（`lazy_paths`）；`knowledge_bridge/workspace.py`（`runtime_workspace`、`on_workspace_switch`、`workspace_override`）；全仓 21 模块零允许名单 AST 检查 | `tests/test_import_time_paths_guard.py` |
| **常驻向量模型占满资源 & 降级无声**：本地 `BAAI/bge-m3` 长期吃光内存/显存，或冷启动失败返回空结果 | `knowledge_bridge/encoder_service.py`（`IDLE_SECONDS = 600`、`serve`）；`knowledge_bridge/retrieval.py`（`query_model_status` 与 `fallback_reason` 回退） | `tests/test_encoder_service.py` |
| **热更新损坏工作区 / 公开仓隐私回流 / 说明书失真**：更新未排空或未验签；公开源码混入私人词；管家自述滞后于源码 | `knowledge_bridge/online_update.py`（`OnlineUpdate`）；`knowledge_bridge/update_quiesce.py`（`UpdateAdmission`）；`knowledge_bridge/product_help.py`（`_evidence_sha256`、`check_stale_topics`）；`scripts/export_source.py` | `tests/test_online_update.py`<br/>`tests/test_update_quiesce.py`<br/>`tests/test_source_export.py`<br/>`tests/test_product_help_current.py` |
