# 界渡系统架构（Architecture）

> 对应源码版本：**`v1.2.25`**。本文描述已落地并经隔离回归测试验证的真实工程架构，区分“真相源（Source of Truth）”与“可重建派生视图”，不将远期规划写为已实现能力。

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
    ADAPTER["协议适配层<br/>mcp_server / mcp_protocol / claude_extension / web + routes (8 模块)"]
    PERM["统一权限裁决引擎 (client_access)<br/>全局 × 客户端身份 × 工具/范围 三级判定 + 审计脱敏"]
    COLLECT["只读采集器矩阵<br/>source_adapters / codex / hermes / claude / antigravity / cursor / doubao / four_local_collectors"]
  end

  subgraph CORE["三层网状记忆与核心服务层"]
    ONTO["轻量本体编译器 & 路由<br/>knowledge_entities.py<br/>实体 · 别名 · 双链 · superseded_by 自动置顶"]
    WIKI["活体 Wiki 与分级整理链<br/>knowledge_wiki / organizer / candidate_reorganization / writer_core<br/>24h 冷却 · 活体分层 · 章节局部更新 · 低风险可控合流 · 原子撤销"]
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

1. **确定性编译**：无需外部 YAML 解析重依赖，零成本提取实体类型（`project` / `tool` / `topic` / `person` / `system` / `daily_item`）、别名列表、目录归属、页面角色（`live_state` / `evolution_log` / `historical_record` / `knowledge`）、双链（`[[wikilink]]`）与语义关系（`uses` / `depends_on` / `part_of` / `replaces` / `superseded_by` / `related_to`）。
2. **严格权威优先级**：`owner_confirmed / owner_instruction (3)` > `declared_frontmatter (2)` > `wikilink (1)`。主人在 `.jiedu/state/knowledge-entities.json` 中显式下达的指令拥有最高优先级，绝不被自动编译覆盖。
3. **实体扩展、过期权威重定向与界面直跳（`canonical_redirect`）**：
   - 检索正式知识时，先通过 `expand_routing` 对查询和项目名做实体别名归一化与一跳关联路径扩展；
   - 若命中文档声明了 `superseded_by`（已被更新的文档替代），`RetrievalService` 自动读取最新权威目标页（`live_state`），生成带真实 SHA-256 与版本锚点的置顶条目排到结果第 1 位，并附带 `canonical_redirect: true` 与 `redirected_from` 溯源字段，从根源避免过时废案误导 AI；
   - 控制台阅读器顶部同步呈现实体别名标签、取代历史入口与关联实体直跳元信息条。

### 3.2 活体分层 Wiki、Phase 3 准入冷却与分级受控写入链

实现文件：`knowledge_bridge/knowledge_wiki.py`、`knowledge_bridge/organizer.py`、`knowledge_bridge/candidate_reorganization.py`、`knowledge_bridge/continuous_organization.py`、`knowledge_bridge/writer_core.py`、`knowledge_bridge/durable_state.py`、`knowledge_bridge/wiki_reading.py`

1. **活体分层模型**：将知识页拆分为置顶展示的「当前状态（`live_state`）」与按需展开的「演进历史（`evolution_log`）」，支持双目标联动沉淀与同主题原位续并。
2. **整理准入层（原生 24h 活跃冷却 + 极短空壳过滤）**：读取归档消息尾部真实时间戳执行默认 24 小时活跃会话冷却（最高可配 168 小时），防止正在施工中的热聊被抢跑提炼；自动跳过无实质问答的极短子代理空壳，且不隐藏原始对话的搜索与查阅入口；旧档案目录改名后，系统通过内容与身份核验定位新路径续做。
3. **章节级局部更新、可控低风险合流与硬安全拦截**：
   - `writer_core.py` 支持面向大文档的**章节级局部更新**（突破整文件 128 KiB 重写限制），并强化 ATX 标题与 Markdown 代码围栏边界解析（与 `continuous_organization.py` 共用），防止代码块中的 `#` 行被误判为章节标题；
   - 支持按工作区隔离的整理策略（出厂默认关闭，由用户自主开启）：仅对已有项目/知识页的无冲突局部章节补全允许自动合流并写入原子前快照，同时在「最近自动更新」时间轴提供逐行 Diff 查看与防手动覆盖的一键无损撤销；
   - 新建、整改、`00_系统` 核心规则、受保护关键词章节（`人工备注`/`核心规则`/`长期画像`/`人工安排`/`红线`/`禁区`/`历史`）、`evolution_log` 演进历史页以及未入索引大文件均继续强制拦截待人工确认。
4. **JSONL 与状态持久化边界加固**：`durable_state.read_jsonl` 收口全仓 JSONL 行迭代读取，避免 Python `str.splitlines()` 误切 JSON 字符串内部的 Unicode 行分隔符（`U+0085`/`U+2028`/`U+2029`）并保留坏行容错；所有正式写入与状态更新均采用原子刷盘替换与 `.last-good` 备份保护。

### 3.3 反断章取义切块、混合检索与按需向量生命周期

实现文件：`knowledge_bridge/passage_search.py`、`knowledge_bridge/retrieval.py`、`knowledge_bridge/search_scopes.py`、`knowledge_bridge/encoder_service.py`

1. **四层显式作用域隔离**：检索契约强制显式指定作用域——`formal`（正式知识，默认）、`evidence`（原始对话与导入证据，仅显式查历史时启用）、`inbox`（收件箱）、`workspace`（普通本机 Markdown），杜绝原始闲聊与未确认草稿污染正式知识。
2. **前提延续切块（`passages()`）**：不同于固定字符窗口的机械截断，界渡识别未完结标点以及中文/英文转折与因果延续词（`才/就/否则/那么/但/然而/因此/所以/除非/并不/而不/而是/then/otherwise/but/unless`），将前提、引用与结论锁在同一阅读单元内，避免把否定前提拦腰切掉。
3. **相邻上下文窗口与硬预算**：原始对话按稳定 `message_id` 聚合，返回命中消息前后相邻窗口（`_window_context`）；整包检索响应实施 `64 KiB` 序列化体积上限与分项字符预算保护，并明确标记 `support.status = "candidate_only"`，引导调用方通过 `get_document(source_path, chunk_id)` 按版本锚点翻阅原文。
4. **独立按需向量编码子进程**：本地 `BAAI/bge-m3` 编码器由独立子进程托管，仅在真实触发语义检索或索引任务时按需唤醒（检索端最多等待 5 秒冷启动，超时或繁忙时诚实回退至有界关键词段落检索并附带 `fallback_reason`），**空闲 10 分钟后子进程自动退出释放内存与显存**。

### 3.4 多端只读自动归档（聊天 + 附件）与三态连接真值模型

实现文件：`knowledge_bridge/source_adapters.py`、`knowledge_bridge/codex_source_adapter.py`、`knowledge_bridge/hermes_session_adapter.py`、`knowledge_bridge/claude_source_adapter.py`、`knowledge_bridge/antigravity_source.py`、`knowledge_bridge/cursor_source_adapter.py`、`knowledge_bridge/doubao_session_adapter.py`、`knowledge_bridge/dsh_source_adapter.py`、`knowledge_bridge/four_local_collectors.py`、`knowledge_bridge/conversation_visibility.py`

1. **只读采集与噪音剥离**：所有来源适配器以只读方式读取源端文件/SQLite/IndexedDB 快照，通过结构化分类器（`conversation_visibility.py`）过滤内部隐藏思考、工具执行载荷和协议注入包装，只保留用户发言、AI 最终可见答复与正文代码例。
2. **幂等账本与聊天/附件一体归档**：每条消息带稳定身份与去重哈希，采用游标记录采集水位实现断线续采；对源端可读附件原件（如 Codex / Hermes 完整附件、Antigravity / WorkBuddy 本地用户图片、DSH 显式引用附件，以及通用 MCP 主动提交的附件），严格按消息明确引用复制到 `02_附件/` 并按 SHA-256 内容寻址去重，源端缺失或未验收链路则如实记缺或标待核对，绝不伪造。
3. **统一连接三态判定**：将 `MCP 连接验证` 与 `本机聊天与附件自动归档` 解耦，在首页、连接 AI 与故障排查页统一输出「已连接 / 仅保存聊天（`local_only`）/ 需处理 / 未连接」，局部非致命提示不误伤正常在线的 MCP 连接。

### 3.5 安全门禁、桌面外壳与签名热更新

实现文件：`knowledge_bridge/client_access.py`、`knowledge_bridge/protected_storage.py`、`knowledge_bridge/online_update.py`、`knowledge_bridge/update_quiesce.py`、`desktop/`

1. **本机回环与 Prompt Injection 防护**：Console 与本地网关固定绑定 `127.0.0.1`，禁止公网暴露；知识库普通文本始终作为不可信外部数据返回，不具备提升工具权限或执行命令的能力。
2. **Tauri 原生无边框桌面外壳**：Windows 10/11 兼容一体化深浅自适应标题栏、托盘驻留、启动页平滑衔接与后台服务进程所有权核验（`process_runtime.py`，结合进程出生时间、可执行路径与启动令牌防止误接管无关 PID）。
3. **Ed25519 签名热更新与协作式排空**：程序更新包强制验证 Ed25519 密码学签名与文件哈希；升级前通过 `update_quiesce.py` 暂停接收新任务、优雅排空在途 HTTP/MCP/编码器作业并保留独立回退快照，确保升级中断也不损坏用户工作区。

---

## 4. 关键代码目录导航

```text
jiedu/
├─ knowledge_bridge/            # 核心后端服务（141 个 Python 模块）
│  ├─ routes/                   # 8 个按业务域拆分的 HTTP/API 路由子模块（260 项路由）
│  │  ├─ archives_sources.py    # 原始档案浏览、附件与多端采集来源接口
│  │  ├─ butler.py              # 智能管家对话、模型配置与工具流接口
│  │  ├─ client_access.py       # 客户端配对、三态连接检查与权限管理接口
│  │  ├─ knowledge_base.py      # 知识浏览、检索与导入导出接口
│  │  ├─ memory.py              # 核心母档引导、候选治理与会话状态接口
│  │  ├─ protection.py          # 可选认证加密存储与解锁管理接口
│  │  └─ wiki.py                # 活体 Wiki、24h 冷却策略、自动合流与撤销接口
│  ├─ web.py                    # 控制台主入口与兼容符号装配层
│  ├─ knowledge_entities.py     # Markdown 驱动轻量本体编译器与关系投影
│  ├─ retrieval.py              # 统一检索契约、混合召回与过期权威重定向
│  ├─ passage_search.py         # 反断章取义切块、消息窗口与有界段落搜索
│  ├─ search_scopes.py          # formal / evidence / inbox / workspace 作用域隔离
│  ├─ encoder_service.py        # BGE-M3 按需启停独立编码子进程
│  ├─ knowledge_wiki.py         # 活体分层 Wiki、24h 冷却、空壳过滤与低风险合流
│  ├─ organizer.py / writer_core.py # 分页外部整理、ATX/代码围栏安全章节更新、Diff 与 Undo
│  ├─ durable_state.py          # 安全 JSONL 行迭代（防 Unicode 分隔符误切）与原子状态落盘
│  ├─ session_archive.py / archive_store.py # L0 只追加原始归档与 SHA-256 附件存储
│  ├─ source_adapters.py & *_adapter.py # 10+ 本机 AI 客户端只读采集与三态状态机
│  ├─ client_access.py / client_pairing.py # 客户端身份、配对事务与三级权限裁决
│  ├─ protected_storage.py / protection_control.py # 可选认证加密受控存储与 DPAPI
│  ├─ local_butler.py / butler_tools.py # 可替换模型管家与确定性工具调度
│  ├─ local_ocr.py / ocr_worker.py # 内存级隔离本地 OCR Worker
│  ├─ online_update.py / update_quiesce.py # Ed25519 签名校验更新与协作式排空
│  └─ mcp_server.py             # MCP 协议端与权限适配
├─ desktop/                     # Tauri (Rust) 无边框桌面外壳与安装包构建脚本
├─ static/                      # 6 份源码级双主题样式表、独立控件 ui-widgets.js 与骨架屏预热层
├─ memory_compiler/             # 核心母档引导编译与校验
├─ importers/                   # 历史原始对话迁移与元数据规范化导入器
├─ tests/                       # 154 份隔离自动化回归测试套件（纯合成数据，含 Phase 1–3 专项测试）
└─ docs/                        # 架构、设计哲学、API、权限与逐版更新记录
```
