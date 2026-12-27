# 界渡全历史真实演进编年史（CHANGELOG）

> **时间公证说明**：为确保每一次演进都有据可查、可独立核验，本文件第一部分中的每一个正式版本（`v1.1.0` – `v1.3.2`）均附带 **GitHub 原生 Release Tag 链接**与精确 **GitHub Commit 链接**——点击即可在 GitHub 页面直接核验服务端记录的提交时间与完整代码变更，所有时间均同步换算为北京时间（`UTC+8`）。
>
> 第二部分记录的是 `v1.1.0` 首次剥离私人资料开源之前的本地原型孵化期（`2026-07` – `2026-10`），如实标注来源于早期本地构建与开发提交留档，不冒充公开仓库早期提交。

---

## 第一部分：公开仓库可核验演进记录（`v1.1.0` – `v1.3.2`）

### 里程碑十：1.3.2 轻装拆包、壳体解耦与可选扩展包体系（2026-12-27）

#### `v1.3.2` · `2026-12-27`（完整安装器全量换壳 + 精简核心与 3 扩展包按需安装）
- **GitHub 核验**：[Release `1.3.2`](https://github.com/xiesjdyka/jiedu/releases/tag/1.3.2) · 控制区解耦 [`0fed54c`](https://github.com/xiesjdyka/jiedu/commit/0fed54c) · 动态端口与 Tauri ACL [`9f35ec2`](https://github.com/xiesjdyka/jiedu/commit/9f35ec2) · 精简核心无 ML 止血 [`29e29d7`](https://github.com/xiesjdyka/jiedu/commit/29e29d7) · 可选扩展管理器 [`949a6e8`](https://github.com/xiesjdyka/jiedu/commit/949a6e8) · 拆包锁定与 CI 门禁 [`6972c3d`](https://github.com/xiesjdyka/jiedu/commit/6972c3d) · 前端 Wave 1+2 [`d4767bc`](https://github.com/xiesjdyka/jiedu/commit/d4767bc)
- **首装瘦身至 50 MB 级精简核心与全仓无 ML 零崩溃**：拆分 `requirements-core.lock.txt`（50 项精简核心）与 `requirements-semantic.lock.txt`（34 项语义增量，剔除 4 项 UMAP 栈并回退 `sklearn.PCA`）；`desktop/installer.iss` 改为仅拉取精简核心 Python 运行时 `jiedu-python-core-3.13.16.zip`；全仓清零顶层 ML/OCR 重导入并修补 7 处后台空转，`anydoc` PDF 文本层支持无 OCR 降级提取，FTS5 检索开箱即用；CI 新增 `slim-core-check` 物理无 ML 独立门禁。
- **软件内可选扩展包管理与 1.3.1 老用户零重下硬链继承**：新增 `knowledge_bridge/extension_manager.py` 与 6 项 `/api/extensions*` 路由（全仓 HTTP 路由扩展至 `275` 项），支持通过双 Ed25519 签名清单（`update.json` + `extensions.json`）在软件内按需下载、断点续传（Range 206）、安全解压、热挂载及卸载 `semantic_runtime`、`bge_m3` 与 `ocr_runtime` 三项扩展；从 `1.3.1` 升级的老用户自动通过只读 NTFS 硬链零重下继承本地已有模型与 OCR 资源（~2.64 GB）。
- **控制目录迁回原生 `.jiedu/control` 与更新仓脱耦**：将控制目录锚点迁回安装目录 `.jiedu/control` 且凭据收拢于控制区内零顶层污染；兼容旧外部 MCP `KNOWLEDGE_BRIDGE_LOCAL_DATA` 透明重定向；`update_store` 脱离已删除旧知识库实现自愈，Rust 桌面壳补齐 `update_stop` 竞态护栏。
- **8765 优先动态端口协商与 Tauri 1.3.2 动态 ACL**：落地 8765 优先 + 确定性端口协商与全链路 `active_console_port` 对齐；加固 `process_runtime.py:matches()` 白名单与 `wait_update_stop` 活体端口核验；Tauri 桌面壳（`1.3.2` / `1.3.2.0`）改为延后动态 `add_capability` 与 `theme_script` 解耦。
- **更新完成弹窗双主题重塑与全站缺失扩展轻引导**：重塑 `#updateNotice` 深浅及无边框双主题样式并单源收口至 `static/shell.css`（全站 `!important` 净减至 `1691`）；新增设置页扩展包管理卡片（`static/extensions.js`）、修复 `update-notice.js` 版本区间与 `-rc.N` 解析并补全 `1.3.0 / 1.3.1 / 1.3.2` 亮点；全站补齐缺失语义/OCR 扩展轻引导，静态缓存升级至 `?v=b4-r12`。

---

### 里程碑九：1.3.0 全量换壳架构升级与 1.3.1 稳定性加固（2026-12-20 – 2026-12-24）

#### `v1.3.1` · `2026-12-24`（程序热更新，保留 `1.3.0` Tauri 原生桌面外壳）
- **GitHub 核验**：[Release `1.3.1`](https://github.com/xiesjdyka/jiedu/releases/tag/1.3.1) · WO-131-A [`50fc549`](https://github.com/xiesjdyka/jiedu/commit/50fc549) · WO-131-B [`fb7df97`](https://github.com/xiesjdyka/jiedu/commit/fb7df97) · 前端收口 [`230a6bd`](https://github.com/xiesjdyka/jiedu/commit/230a6bd)
- **采集兼容性与空壳无损治理**：兼容 Claude 桌面端 `3.2.hub` 缓存格式并在全不可读时输出明确升级告警（`/api/local-sources/status` 顶层透出 `current_session_ids` / `current_decode_errors`）；Antigravity 采集器阻断无用户发言纯助手空壳入档并持久化 `subagent_excluded`，对存量 `user_count == 0` 空壳实施 100% 无损可见性隐藏，`butler_tools.py` 归档与附件读取同步过排除表并透传工作区上下文。
- **检索、脱敏、写入自愈与非 NTFS 兜底**：FTS5 补齐分目录/项目下推过滤、CTE 精确总扫描数（消除无过滤 >128 文件漏检截断）并将 `dirty_files` 提权至 `fts_files` 之前；MCP 检索脱敏扩展至 JSON/单引号/转义引号键值对及标题字段并收紧占位符边界；`Writer.apply`/`undo` 新增延迟审计队列 `audit.pending.jsonl` 与因果保序自愈；`organizer.py` 加固 CommonMark 未闭合围栏闭合与逐会话用户原话锚点核验；补齐 `superseded_by` 大小写无关解析、非 NTFS 硬链接回退清理与 `raw_chat_importer` 写前层级安全回退。
- **收件箱归位指令、通用 MCP 轻引导与前端收口**：`/api/wiki/guide` 新增工作区强绑定 `inbox_organize_prompt`（配套前端「收件箱独立资料归位」折叠指令卡）；MCP 握手内置面向全体用户的通用 `instructions` 与单连接一次性 `bootstrap_hint`；前端修复管家切库/删会话误清状态、清理无头 `showFirstRunGuide()` 死代码、补充加密态附件明文提示并对齐 `?v=b4-r10` 缓存戳；CI `source-install` 升级为 Python `3.12` + `3.13` 双版本并行矩阵。

#### `v1.3.0` · `2026-12-20 18:31`（完整安装器全量换壳，刷新 Tauri 1.3.0 原生桌面外壳）
- **GitHub 核验**：[Release `1.3.0`](https://github.com/xiesjdyka/jiedu/releases/tag/1.3.0) · Tag [`9c8d7c2`](https://github.com/xiesjdyka/jiedu/commit/9c8d7c2) · Release [`8ae75f0`](https://github.com/xiesjdyka/jiedu/commit/8ae75f0) · 前端 Wave 1+2 [`ddd5424`](https://github.com/xiesjdyka/jiedu/commit/ddd5424) · 桌面壳改造 [`002cea8`](https://github.com/xiesjdyka/jiedu/commit/002cea8) · 无重启热切工作区 [`a97186a`](https://github.com/xiesjdyka/jiedu/commit/a97186a) / [`8542e0f`](https://github.com/xiesjdyka/jiedu/commit/8542e0f) · FTS5 检索与后台止血 [`3521793`](https://github.com/xiesjdyka/jiedu/commit/3521793) / [`7712f31`](https://github.com/xiesjdyka/jiedu/commit/7712f31) · 管家多协议与文档附件 [`958896e`](https://github.com/xiesjdyka/jiedu/commit/958896e) / [`fa4f1fd`](https://github.com/xiesjdyka/jiedu/commit/fa4f1fd) · 附件冷仓与采集器根治 [`c3ecfc6`](https://github.com/xiesjdyka/jiedu/commit/c3ecfc6) / [`93b06ba`](https://github.com/xiesjdyka/jiedu/commit/93b06ba) / [`3f62cec`](https://github.com/xiesjdyka/jiedu/commit/3f62cec) / [`f6a12cc`](https://github.com/xiesjdyka/jiedu/commit/f6a12cc) / [`f4665c3`](https://github.com/xiesjdyka/jiedu/commit/f4665c3)
- **智能管家多协议预设、思考强度分档与文档拖拽附件**：新增 `butler_protocols.py`、`butler_provider_presets.json` 与 `butler_documents.py`，支持 `openai_chat`、`openai_responses`（固定 `store=false`）、`anthropic_messages`、`gemini_generate_content` 四协议适配、7 项官方 API 预设（OpenAI / Anthropic / Gemini / DeepSeek / 阿里云百炼 / 自部署千问 / 自定义）、思考强度分档（`low` / `medium` / `high`）及 47 种本地文档（PDF / Office / 代码 / Markdown 等，单文件 8 MiB、每轮共享 4 件 / 16 MiB）拖拽解析发送；优化 `_delta` 批量刷盘与向量子进程退出等待；落地产品能力单一来源 v2（`schema_version: 2`，证据漂移时保留正文并附带复核提醒）。
- **无重启工作区热切换与跨工作区严格隔离**：新增 `workspace_switch.py` 7 阶段热切换协调器、运行态生命周期隔离钩子、全局 `RuntimeMutationToken` 互斥锁与跨进程 Watcher 握手切换协议，支持已有工作区之间不重启服务平滑切换且确保前后端状态零串台（全仓 HTTP 路由扩展至 `269` 项，导入期静态路径 AST 三表允许名单保持 `0/0/0`）。
- **SQLite FTS5 全范围检索、短空壳降权与检索热路径止血**：新增 `passage_index.py` 实现 SQLite FTS5 2-gram 四作用域全范围倒排召回索引（`journal_mode=DELETE`、`contentless_delete=1`）与未豁免极短对话空壳自动 `0.35x` 降权；修复 RRF 融合、停用词、重定位、选集 `O(N²)` 与纯日期闭区间校验，加固外部 MCP 敏感凭据自动脱敏（`redaction.py`）与切库拦截。
- **独立知识库附件 CAS 硬链接池、大文件冷仓待确认与三大采集器止血**：新增 `attachment_policy.py` 升级四道安全护栏、`.jiedu/blobs/` CAS 硬链接去重池与超过 50 MiB 大文件冷仓待确认队列（`.jiedu/cold-blobs/`），并补齐 Claude 官方导出原位补洞；根治 Antigravity 热 WAL 与子代理噪音并打通 `@[文件]` 与外链单文件实体归档；实现 Claude 本机日志自动定位与写放大抑制、Codex `turn_id` 锚点去重及采集器确定性冲突写放大止血。
- **后台指数退避、保护存储优化与 Tauri 1.3.0 桌面壳全量换壳（WO-007）**：落地 7 采集器统一指数退避唤醒（10s→60s→300s）、Hermes 未安装静默降噪、自动锁定按需休眠等待及受保护存储热路径计数缓存与单损坏对象容错；全面刷新 Tauri 原生桌面外壳（`1.2.23` → `1.3.0`），取消托盘还原强最大化、新增零依赖 Rust 原生版本校验并恢复 WebView2 网页拖拽（配合前端全站空白区防跳转兜底，静态资源更新至 `?v=b4-r9`），CI 同步扩充至 **75 个 Python 测试模块 + 1 个 JS 测试 + `product_help --check` + 8 个 Rust 单测（`cargo test --locked`）**。

---

### 里程碑八：官方导出包无损导入、隐私与 MCP 纵深加固、`03_知识` 条件路由与全仓路径动态化收官（2026-12-13 – 2026-12-15）

#### `v1.2.28` · `2026-12-15 20:36`（程序热更新，保留 `1.2.23` 无边框桌面外壳）
- **GitHub 核验**：[Release `1.2.28`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.28) · Release [`7f0710d`](https://github.com/xiesjdyka/jiedu/commit/7f0710d) · 条件路由与一跳召回 [`5fd1617`](https://github.com/xiesjdyka/jiedu/commit/5fd1617) · 路径动态化批次 2–4 [`6c2605d`](https://github.com/xiesjdyka/jiedu/commit/6c2605d) / [`2758fa7`](https://github.com/xiesjdyka/jiedu/commit/2758fa7) / [`c574c91`](https://github.com/xiesjdyka/jiedu/commit/c574c91) · 管家融入主壳体与界面精修 [`e892fdd`](https://github.com/xiesjdyka/jiedu/commit/e892fdd) · [更新说明](docs/changes-1.2.28.md)
- **21 模块运行期路径动态化收官与 AST 零冻结白名单**：完成批次 2 至批次 4（覆盖 `core`/`session_manager`/`web`/`watcher`/`knowledge_governance`、证据与会话链 8 模块及治理收官 6 模块）的运行期路径动态化改造与 `on_workspace_switch` 缓存清理钩子；`tests/test_import_time_paths_guard.py` 中三张导入期静态路径 AST 允许名单全部清零为 `{}`，为未来免重启安全切换工作区打通全部底层前提（当前控制台运行链路仍保持受控重启切换流程）。
- **`03_知识/` 条件路由融合、一跳召回修复与管家职责强化**：在 `knowledge_entities.py` 落地零外部依赖的 `triggers` / `applies_when` / `not_when` 条件路由解析与评估（仅对 `03_知识/` 生效）；`passage_search.py` 与 `retrieval.py` 修复零词面命中时一跳关联与条件触发被跳过的问题，支持 `not_when` 精准降权与 `canonical_redirect` 规避不适用目标；`local_butler.py` 明确「产品导览 / 知识查证 / 本机排障」三项职责，`prompt_templates.py` 新增临时限定词禁泛化为永久规则约束；新增 615 行专项回归 `tests/test_active_association_routing.py`，CI 覆盖扩容至 **56 个 Python 测试模块 + 1 个 JS 测试**。
- **管家融入主壳体与全站界面精修**：将智能管家页深度融入主界面壳体（保留主侧栏、支持 ≥1280px 历史窄栏折叠记忆、顶栏「更多」弹层、输入区快捷三档检索范围切换器 `#butlerScopeButton` 与答复出处小卡 `sourceChips`）；清理全站套娃双边框与冗余死样式（其中 `access.css`/`home.css`/`knowledge.css` 净瘦约 9 KB，并重构 `butler.css`/`shell.css` 主壳体布局与多级折叠引导线），统一弹窗默认标题焦点与深浅主题禁用按钮对比度，静态缓存更新至 `?v=b4-r7`。

#### `v1.2.27` · `2026-12-13 23:01`（程序热更新，保留 `1.2.23` 无边框桌面外壳）
- **GitHub 核验**：[Release `1.2.27`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.27) · Tag [`8a32a09`](https://github.com/xiesjdyka/jiedu/commit/8a32a09) · Release [`7194247`](https://github.com/xiesjdyka/jiedu/commit/7194247) · 隐私/MCP/说明书/CI 加固 [`7394d27`](https://github.com/xiesjdyka/jiedu/commit/7394d27) · 官方导出包与项目体检 [`c791da1`](https://github.com/xiesjdyka/jiedu/commit/c791da1) · 路径动态化批次 1 [`bec0601`](https://github.com/xiesjdyka/jiedu/commit/bec0601) · 前端界面与展示图上线 [`57e9dea`](https://github.com/xiesjdyka/jiedu/commit/57e9dea) · [更新说明](docs/changes-1.2.27.md)
- **ChatGPT / Claude 官方导出包（`.zip`）无损导入与项目体检提示词**：新增 `knowledge_bridge/official_export_import.py`（含 Zip Slip / 符号链接 / Zip Bomb 体积与压缩比硬防护）及 `POST /api/original-archives/official-export/{preview|import}`（全仓 HTTP 路由增至 263 项），配套前端拖拽与本机大包路径两步预览导入界面；新增 `claude_web` 来源注册；在 `prompt_templates.py` 与 `GET /api/wiki/guide` 新增「项目体检与归并重整」两阶段提示词及前端默认折叠入口；`organizer.py` 与 `session_archive.py` 纳入 `TOOL` 角色围栏防幻觉双保险；新增 1,029 行回归 `tests/test_official_export_import.py`。
- **隐私纵深安全、MCP 4 处权限补洞与 28 项管家说明书焕新**：彻底清零公开仓（含 `session_archive.py`、`memory_compiler/compiler.py` 与测试夹具）个人隐私词，并在 `tests/test_product_help_current.py` 建立不可逆加盐 SHA-256 防回流单测；封堵 MCP 4 处权限与审计缺口（`session_status`、`session_end`、`refresh_memory_context` 及 `POST /api/client-access/wiki/status` 双重 `formal+evidence` 读权校验）；`scripts/mcp_stdio.py` 支持透传 `--tool-profile` 并拒绝非 `stdio` 传输参数；`writer_core.atomic` 统一复用 `durable_state.replace_bytes`（12 次 Windows 文件锁重试 + `fsync`）；重写全部 28 项 `product_capabilities.json` 说明书并支持 CRLF/LF 无关哈希与 `--check`/`--refresh-hashes` CLI；隔离 3 处污染 `data/` 的单测并将 CI 由 36 扩容至 55 个 Python 测试模块（`8a32a09` 同步修复 `test_hermes_worker_recovery` 的 `selected_db_path` 隔离 mock）。
- **路径动态化底座（批次 1）与首页高清展示图上线**：新增 `knowledge_bridge/_lazy_paths.py`（PEP 562 兼容 mock 懒路径代理）、`workspace.py` 运行期指针与 `ContextVar` 隔离 API、L 族 5 模块动态化及 `tests/test_import_time_paths_guard.py` AST 守卫；上线 2 张 `2880×1800` 脱敏高清展示图（`docs/assets/home-studio.png` 与 `wiki-diff.png`）并正式启用 README 首页展示，静态资源升级至 `?v=b4-r4`。

---

### 里程碑七：Phase 3 整理治理、全栈架构瘦身、MCP 瘦身与原话防幻觉门禁（2026-12-11 – 2026-12-13）

#### `v1.2.26` · `2026-12-13 15:19`（程序热更新，保留 `1.2.23` 无边框桌面外壳）
- **GitHub 核验**：[Release `1.2.26`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.26) · Release [`529924c`](https://github.com/xiesjdyka/jiedu/commit/529924c) · MCP 瘦身与原话门禁 [`fdc4162`](https://github.com/xiesjdyka/jiedu/commit/fdc4162) · 知识页视图融合与诊断透明化 [`9cb6701`](https://github.com/xiesjdyka/jiedu/commit/9cb6701) · Hermes 冲突根治与来源诊断 [`944582e`](https://github.com/xiesjdyka/jiedu/commit/944582e) · 归档检索与合流边界修复 [`5ae2e21`](https://github.com/xiesjdyka/jiedu/commit/5ae2e21) · [更新说明](docs/changes-1.2.26.md)
- **MCP 工具面按权限档位瘦身与单入口收口**：新增 `--tool-profile` / `KNOWLEDGE_BRIDGE_TOOL_PROFILE` 三档可见度控制（`core` 默认 / `organizer` / `full`）；默认 `core` 档位从 43 项注册工具瘦身至 11 个核心日常工具，将 15 个批量整理/活体百科/连续整理动作收口为统一入口 `knowledge_organize(action, payload)`；5 个受保护工具仅在客户端持有有效 `protected` 作用域 `ASK` 授权策略时才动态暴露，11 个历史兼容工具在日常档位隐藏以显著降低客户端上下文工具负担。
- **聊天来源 `user` 原话防幻觉硬门禁与整理引导规范**：在 `organizer.py` 新增 `assess_user_evidence_anchor`（结合权威 `messages.jsonl` 与防伪造代码围栏解析精确判定引用消息的真实角色）；聊天来源改写画像、规则、状态或项目决定时必须附带有效用户原话证据锚点（`03_知识/` 非规范性客观实战方法卡豁免），缺失锚点将在低风险自动合流与连续自动整理中强制拦截转人工审核；整理引导同步确立未拍板事项写入 `## 待确认` 留白规范（禁止完形填空）及 `03_知识/` 跨项目实战方法卡沉淀规则。
- **Hermes 渠道冲突根治与本地来源透明诊断/按源重试**：根治 Hermes 渠道名变更导致的会话归档冲突卡死，并对单行数据异常实行行级隔离与错误计数（新增 294 行恢复回归测试）；为全量本地来源补充结构化只读 `diagnostics` 字段并新增 `POST /api/local-sources/{source_id}/retry` 按源精确重试接口；升级「故障排查」界面将详情拆分为「AI 连接」与「聊天自动保存」独立标态，直接呈现后端真实 `last_error` 与可折叠技术详情、补全历史补存状态映射，并新增「复制诊断信息给 AI 排查」一键脱敏纯文本摘要功能。
- **知识页顶栏视图融合与底层边界加固**：将「活体百科（知识百科）」视图浮出至「知识」页顶栏与「资料档案」直接切换（保持侧栏选中映射与可选链保护）并升级静态缓存版本至 `?v=b4-r2`；修复会话改名后的归档附件 SHA-256 实时投影（`attachment_integrity.session_attachment`）、`superseded_by` 多跳无环替代链终态追踪与 `excerpt_budget` 预算扣减（`retrieval.py`）、自动合流 `WriterCommitError` 异常上报与 `audit.jsonl` 末尾换行防撕裂（`writer_core.py`）、超长尾消息活跃时间读取（`_tail_message_rows`）、原始导入跳过内部附件/元数据目录及 3 处历史遗留单测。

#### `v1.2.25` · `2026-12-12 17:53`（程序热更新，保留 `1.2.23` 无边框桌面外壳）
- **GitHub 核验**：[Release `1.2.25`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.25) · Release [`7e64ed2`](https://github.com/xiesjdyka/jiedu/commit/7e64ed2) · 后端路由拆分 [`75d1504`](https://github.com/xiesjdyka/jiedu/commit/75d1504) · 边界修复 [`1ea3509`](https://github.com/xiesjdyka/jiedu/commit/1ea3509) · 前端归并 [`61499c0`](https://github.com/xiesjdyka/jiedu/commit/61499c0) · [更新说明](docs/changes-1.2.25.md)
- **后端架构瘦身与路由模块化**：清理确认无引用的历史死文件（根 `knowledge_wiki.py`、`knowledge_bridge/workspace_migration.py`）并移除 `knowledge_bridge/product_capabilities.json` 中对应的死文件引用；将 3,700+ 行单体 `knowledge_bridge/web.py` 按业务域拆分为 `knowledge_bridge/routes/` 下 7 个业务域路由子模块（`archives_sources.py`、`butler.py`、`client_access.py`、`knowledge_base.py`、`memory.py`、`protection.py`、`wiki.py`，含 `__init__.py` 装配入口共 8 个文件），保持全部 260 项路由注册与 422 项顶层导出符号 100% 兼容。
- **JSONL 与 Markdown 边界安全修复**：新增 `durable_state.read_jsonl` 基础行迭代读取并修复多处 `str.splitlines()` 误切 JSON 字符串内 Unicode 行分隔符（`U+0085`/`U+2028`/`U+2029`）的边界缺陷；强化 `writer_core.py` 的 ATX 标题与代码围栏边界解析并由 `continuous_organization.py` 统一复用；强化演进历史页、`evolution_log` 与未入索引大文件的自动合流拦截。
- **前端样式与控件体系大瘦身**：将 20 层分散样式表归并重构为 6 份源码级样式表（`style.css`、`shell.css`、`home.css`、`knowledge.css`、`access.css`、`butler.css`），清零重复 ID 与死规则；拆出独立控件模块 `static/ui-widgets.js` 并彻底退役 `static/pages-studio.js`，修复管家下拉框挂载时序及三处交互盲区样式回归。

#### `v1.2.24` · `2026-12-11 21:50`（程序热更新，保留 `1.2.23` 无边框桌面外壳）
- **GitHub 核验**：[Release `1.2.24`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.24) · Release [`8bc89bf`](https://github.com/xiesjdyka/jiedu/commit/8bc89bf) · 功能提交 [`21e1f46`](https://github.com/xiesjdyka/jiedu/commit/21e1f46) · [更新说明](docs/changes-1.2.24.md)
- **Phase 3 整理准入层（24 小时活跃冷却 + 极短空壳过滤）**：读取归档消息尾部真实时间戳原生实施 24 小时活跃会话冷却（可配上限 168 小时），防止正在进行中的活跃对话被抢跑提炼；自动跳过无实质问答的极短子代理空壳，同时完整保留原始对话的搜索与查阅可见性。
- **低风险局部更新可控自动合流与一键撤销**：新增按工作区隔离的整理规则策略（出厂默认关闭，由用户自主开启），仅对已有项目/知识页的无冲突局部章节补全自动落盘并写入原子前快照；新建、整改、系统核心规则、受保护关键词章节（如人工备注/核心规则/长期画像/红线/禁区/历史）与演进归档均继续严格拦截待人工确认；新增「最近自动更新」时间轴支持查看 Diff 与一键无损撤销（若文件事后被手动修改则自动防覆盖保护），配套 856 行专项测试 `tests/test_phase3_wiki_automation.py`。
- **知识本体展示深化与浅色模式修复**：补齐实体别名标签、取代历史入口、关联实体直跳与知识阅读器顶部元信息条；彻底修复浅色主题下弹窗、指引与原文吸顶条的对比度故障及 `update-notice.js` 空指针隐患。

---

### 里程碑六：三层网状记忆成型、全链路预热与无边框一体桌面端（2026-12-10）

#### `v1.2.23` · `2026-12-10 22:00`（完整安装器）
- **GitHub 核验**：[Release `1.2.23`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.23) · Commit [`a2099c7`](https://github.com/xiesjdyka/jiedu/commit/a2099c7) · 功能提交 [`ee8d43f`](https://github.com/xiesjdyka/jiedu/commit/ee8d43f) · [更新说明](docs/changes-1.2.23.md)
- **无边框一体化桌面壳**：上线 Windows 10/11 全兼容无边框一体化标题栏，深浅双主题自动融入界面画布，支持启动页无闪烁衔接、标题栏拖拽、双击最大化/还原与托盘收起。
- **连接与本机采集边界收敛**：将「仅本机采集、未连接 MCP（`local_only`）」在连接 AI、首页圆环与聊天记录中统一口径为「仅存聊天」，不再误标绿色已连接；删除连接时支持按需同步暂停活跃的本机采集器（含 Hermes 每源独立暂停与幂等防写脏保护）。
- **异步体验与界面收口**：根除智能管家侧栏选中态双层重影与已归档对话弹窗排版冲突；全站异步卡片与列表补齐统一骨架屏占位、加载失败退出态与工作区隔离首帧快照；移除「整理知识」泛用文案中的 Codex 硬编码。

#### `v1.2.22` · `2026-12-10 16:29`（程序热更新）
- **GitHub 核验**：[Release `1.2.22`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.22) · Commit [`6db9217`](https://github.com/xiesjdyka/jiedu/commit/6db9217) · 功能提交 [`ab18077`](https://github.com/xiesjdyka/jiedu/commit/ab18077) · [更新说明](docs/changes-1.2.22.md)
- **连接三态误判修复**：未安装软件且配置缺失的历史连接统一回归「未连接」；正常工作的 Claude / Antigravity MCP 连接不再被本机采集器非致命局部提示降级为「需处理」；自定义客户端按实例独立计算状态互不串台。
- **全链路 SWR 预热与首帧瞬显**：首页概览、最近动态、来源状态与聊天记录列表升级为启动预热 + 过期先返旧快照并后台单飞刷新，显著降低启动与切页等待。
- **检索预算参数对齐 & 顶栏重排**：统一 `/api/search`、MCP 与客户端接入检索的 `limit` / `candidate_budget` / `excerpt_budget` 静默夹紧规则；首页全局搜索、外观切换与运行状态收齐为同一行等高控件。

#### `v1.2.21` · `2026-12-10 14:55`（完整安装器）
- **GitHub 核验**：[Release `1.2.21`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.21) · Commit [`bd80182`](https://github.com/xiesjdyka/jiedu/commit/bd80182) · 功能提交 [`3a103f4`](https://github.com/xiesjdyka/jiedu/commit/3a103f4)
- **Phase 2 轻量本体路由（Ontology）正式落地**：大幅扩展 `knowledge_entities.py`（+881 行），落地纯 Markdown 驱动的轻量本体编译器（实体类型、别名、`[[双链]]`、语义关系与主人指令最高优先级）；在 `retrieval.py` 实现实体路由扩展与 `superseded_by` 过期文档自动权威重定向置顶（`canonical_redirect`）。
- **全链路提速、界面重塑与启动页升级**：同步优化多接口响应延迟、升级桌面原生启动页并新增 656 行 Phase 2 隔离回归测试（`tests/test_phase2_b_line.py`）。

#### `v1.2.20` · `2026-12-10 09:13`（程序热更新）
- **GitHub 核验**：[Release `1.2.20`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.20) · Commit [`9ea1e1e`](https://github.com/xiesjdyka/jiedu/commit/9ea1e1e) · 功能提交 [`9e2c87e`](https://github.com/xiesjdyka/jiedu/commit/9e2c87e) · [更新说明](docs/changes-1.2.20.md)
- **知识百科「活体分层」与版本历史抽屉**：项目「当前状态（`live_state`）」置顶展示，历史演进记录（`evolution_log`）按需展开；支持逐行改动对比、查看原话依据及单步安全撤回。
- **章节级局部更新引擎**：`writer_core.py` 支持章节级局部更新（突破 128 KiB 整文件重写限制）、双目标演进历史联动沉淀与同主题原位续并；放宽非关键授权变更导致的重复重整。
- **高延迟优化与回归加固**：修复管家对话页欢迎光球遮挡历史消息的问题；降低高频轮询、全盘哈希校验与长对话分页卡顿；新增 740 行 Phase 1 专项测试（`tests/test_phase1_b_line.py`）。

---

### 里程碑五：Antigravity / Claude 深度接入、阅读流重构与更新事务归拢（2026-11-22 – 2026-12-07）

| 版本 | 北京时间（UTC+8） | 交付形态 | GitHub 核验（Tag / Commit） | 核心改动说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1.2.19`** | `2026-12-07 23:19` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.19) · [`0dd32c4`](https://github.com/xiesjdyka/jiedu/commit/0dd32c4) | 修复 Claude 专属扩展真读后状态随近期验证过期丢失的问题，优化手动检查反馈并统一全站状态（[详情](docs/changes-1.2.19.md)） |
| **`v1.2.18`** | `2026-12-05 20:27` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.18) · [`cbf7d26`](https://github.com/xiesjdyka/jiedu/commit/cbf7d26) | 修复旧档案目录改名后阻塞知识 Wiki 每日整理的问题（核验新路径续做）；修复 Windows 文件短暂占用致 Claude 扩展准备失败（[详情](docs/changes-1.2.18.md)） |
| **`v1.2.17`** | `2026-12-04 21:18` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.17) · [`5550276`](https://github.com/xiesjdyka/jiedu/commit/5550276) | 「连接 AI → Claude」增加显式扩展包准备与下载入口，恢复交付时不覆写未校验包（[详情](docs/changes-1.2.17.md)） |
| **`v1.2.16`** | `2026-12-02 14:43` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.16) · [`6e92a5f`](https://github.com/xiesjdyka/jiedu/commit/6e92a5f) | 首页、「连接 AI」与「故障排查」共用同一连接状态源；修复改其他设置致已验证 Antigravity 误报未连接（[详情](docs/changes-1.2.16.md)） |
| **`v1.2.15`** | `2026-12-02 10:34` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.15) · [`fb782ff`](https://github.com/xiesjdyka/jiedu/commit/fb782ff) | 首页改为数据就绪且可见后播放启动脉冲；自定义 MCP 客户端支持未连接时轮换密钥与删除连接（[详情](docs/changes-1.2.15.md)） |
| **`v1.2.14`** | `2026-11-25 01:16` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.14) · [`14f9cdf`](https://github.com/xiesjdyka/jiedu/commit/14f9cdf) | 将更新助手、事务记录与回退副本统一归拢至界渡受管维护目录（[详情](docs/changes-1.2.14.md)） |
| **`v1.2.13`** | `2026-11-24 12:21` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.13) · [`568ed4a`](https://github.com/xiesjdyka/jiedu/commit/568ed4a) | 未连接客户端统一显示接入步骤与锁定权限预览；OpenCode 等断开后正确回归接入页（[详情](docs/changes-1.2.13.md)） |
| **`v1.2.12`** | `2026-11-23 17:10` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.12) · [`65d045f`](https://github.com/xiesjdyka/jiedu/commit/65d045f) | 新增 **Antigravity MCP 引导提示词接入**与真实读取验证，详情内支持管理聊天采集范围（[详情](docs/changes-1.2.12.md)） |
| **`v1.2.11`** | `2026-11-23 12:08` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.11) · [`481225d`](https://github.com/xiesjdyka/jiedu/commit/481225d) | 将 Antigravity 纳入「连接 AI」主列表，修复来源管理按钮重叠（[详情](docs/changes-1.2.11.md)） |
| **`v1.2.10`** | `2026-11-23 11:27` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.10) · [`9ff54b0`](https://github.com/xiesjdyka/jiedu/commit/9ff54b0) | 首次上线 **Antigravity 本机聊天与本地图片只读归档**，无需 MCP 配对即可启用（[详情](docs/changes-1.2.10.md)） |
| **`v1.2.9`** | `2026-11-22 15:22` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.9) · [`cdab16e`](https://github.com/xiesjdyka/jiedu/commit/cdab16e) | 聊天记录升级为全宽文档流；桌面窗口启动最大化、原生标题栏随主题切换、启用新版蓝紫图标（[详情](docs/changes-1.2.9.md)） |

---

### 里程碑四：47 轮全站前端重构正式合入 & 优雅排空更新（2026-11-14 – 2026-11-17）

| 版本 | 北京时间（UTC+8） | 交付形态 | GitHub 核验（Tag / Commit） | 核心改动说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1.2.8`** | `2026-11-17 22:12` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.8) · [`f4c9fbc`](https://github.com/xiesjdyka/jiedu/commit/f4c9fbc) | **正式合入 47 轮视觉重构！** 全新「暖调晨雾 / 深色曜石」无界悬浮主副双盘首页与 56 天底部光波律动条；统一四态颜色与故障排查页；修复会话刷新页与首次原始档案扫描（[详情](docs/changes-1.2.8.md)） |
| **`v1.2.7`** | `2026-11-14 15:19` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.7) · [`04ef38b`](https://github.com/xiesjdyka/jiedu/commit/04ef38b) | 引入**协作式优雅停机更新机制（`update_quiesce.py`）**：升级前暂停新任务、排空在途 HTTP/MCP/编码器作业后安全退出（[详情](docs/changes-1.2.7.md)） |

---

### 里程碑三：Windows 启动加固 & Claude Desktop 深度兼容（2026-11-01 – 2026-11-11）

| 版本 | 北京时间（UTC+8） | 交付形态 | GitHub 核验（Tag / Commit） | 核心改动说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1.2.6`** | `2026-11-11 04:25` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.6) · [`bac9175`](https://github.com/xiesjdyka/jiedu/commit/bac9175) | 修复 Claude Desktop 中 Cowork / Code 模式的 MCP 协议回退失败（[详情](docs/changes-1.2.6.md)） |
| **`v1.2.5`** | `2026-11-10 22:39` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.5) · [`dd07e96`](https://github.com/xiesjdyka/jiedu/commit/dd07e96) | 修复 Claude Desktop 扩展初始化超时，接入内置 Node 宿主消息通道转发 MCP stdio（[详情](docs/changes-1.2.5.md)） |
| **`v1.2.4`** | `2026-11-10 10:31` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.4) · [`6d665a1`](https://github.com/xiesjdyka/jiedu/commit/6d665a1) | 完善 Claude Desktop 专属 MCPB 扩展清单核验与旧身份平滑刷新（[详情](docs/changes-1.2.4.md)） |
| **`v1.2.3`** | `2026-11-02 20:45` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.3) · [`8f4d37c`](https://github.com/xiesjdyka/jiedu/commit/8f4d37c) | 修复部分 Windows 环境下因 Job 归属误判导致的独立启动被拒问题，引入进程出生时间、路径与启动令牌核验（[详情](docs/changes-1.2.3.md)） |
| **`v1.2.2`** | `2026-11-01 21:05` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.2) · [`ec57fe4`](https://github.com/xiesjdyka/jiedu/commit/ec57fe4) | 管家改为按模型真实容量动态计算输出；修复 Claude IndexedDB 采集单条异常阻断问题；连接页区分当前、近期与历史读取（[详情](docs/changes-1.2.2.md)） |

---

### 里程碑二：多客户端生态扩张与普通用户工作流重塑（2026-10-24 – 2026-10-25）

| 版本 | 北京时间（UTC+8） | 交付形态 | GitHub 核验（Tag / Commit） | 核心改动说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1.2.1`** | `2026-10-25 00:19` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.1) · [`64f4d6a`](https://github.com/xiesjdyka/jiedu/commit/64f4d6a) | 统一程序、原生外壳、安装器与签名清单编号体系至 `1.2.x`（[详情](docs/changes-1.2.1.md)） |
| **`v1.1.10`** | `2026-10-24 23:37` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.10) · [`933e96f`](https://github.com/xiesjdyka/jiedu/commit/933e96f) | 普通用户界面首次大重排：明确拆分「聊天记录 / 整理知识 / 连接 AI / 故障排查」，大幅减少开发术语（[详情](docs/changes-1.1.10.md)） |
| **`v1.1.9`** | `2026-10-24 18:04` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.9) · [`6e775cc`](https://github.com/xiesjdyka/jiedu/commit/6e775cc) | **大幅扩张多端只读采集矩阵**（新增 DSH、Claude、Cursor、WorkBuddy、OpenCode、ZCode 适配）；上线**按需启动、闲置 10 分钟自动退出释放资源的独立向量服务**；确立固定证据窗口容忍后续追加的稳定增量整理机制（[详情](docs/changes-20261024.md)） |

---

### 里程碑一：首次 MIT 正式开源与知识 Wiki 闭环（2026-10-18 – 2026-10-21）

| 版本 | 北京时间（UTC+8） | 交付形态 | GitHub 核验（Tag / Commit） | 核心改动说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1.1.8`** | `2026-10-21 20:35` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.8) · [`3c93ecd`](https://github.com/xiesjdyka/jiedu/commit/3c93ecd) | 修复知识 Wiki 旧建议在同内容重导出时误判过期的问题，支持按逐来源快照断点续读 |
| **`v1.1.7-m1`** | `2026-10-21 12:20` | 维护包 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.7-maintenance.1) · [`72f3596`](https://github.com/xiesjdyka/jiedu/commit/72f3596) | 补全工作区绑定的每日 Wiki 整理任务提示词与预览 |
| **`v1.1.7`** | `2026-10-21 10:46` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.7) · [`8c96a2a`](https://github.com/xiesjdyka/jiedu/commit/8c96a2a) | 新增 Codex / Hermes 快捷接入卡，确立“必须真实只读验证才算已接通”规则 |
| **`v1.1.6`** | `2026-10-21 09:05` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.6) · [`ab7d81e`](https://github.com/xiesjdyka/jiedu/commit/ab7d81e) | 新增更新摘要页、非开发者可读 Wiki 指引、及基于正式母档生成新会话启动提示词 |
| **`v1.1.5`** | `2026-10-21 03:22` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.5) · [`f355865`](https://github.com/xiesjdyka/jiedu/commit/f355865) | Codex 默认补齐 JSONL + SQLite 历史并持续采集；新增本机普通 Markdown 独立 `workspace` 语义索引 |
| **`v1.1.4`** | `2026-10-21 01:02` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.4) · [`9b75c62`](https://github.com/xiesjdyka/jiedu/commit/9b75c62) | 修复 Windows 安装版 Codex MCP 启动路径绑定与密钥轮换；在线更新支持断点续传与响应校验 |
| **`v1.1.3`** | `2026-10-20 12:57` | 程序更新 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.3) · [`9edf659`](https://github.com/xiesjdyka/jiedu/commit/9edf659) | 修复 Windows 首次初始化工作区后受控重启未加载所选路径的问题 |
| **`v1.1.2`** | `2026-10-19 22:10` | 完整安装器 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.2) · [`7113fe3`](https://github.com/xiesjdyka/jiedu/commit/7113fe3) | 推出 `16 MiB` 联网安装器（自动下载校验隔离 Python 3.13、`BAAI/bge-m3` 与离线 OCR）；上线管家思考切换、外部模型原图提问与只读历史核查工具 |
| **`v1.1.1`** | `2026-10-18 23:39` | 初始维护 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.1) · [`758b461`](https://github.com/xiesjdyka/jiedu/commit/758b461) | 首次公开发布后元数据对齐与 MIT 作者署名（[`9fa29da`](https://github.com/xiesjdyka/jiedu/commit/9fa29da)） |
| **`v1.1.0`** | `2026-10-18 20:52` | 首次开源 | [Tag](https://github.com/xiesjdyka/jiedu/releases/tag/1.1.0) · [`c06bf6c`](https://github.com/xiesjdyka/jiedu/commit/c06bf6c) | **界渡首次以 MIT 协议公开发布源码！** 剥离所有私人知识库、聊天记录与密钥，建立 `public-source-files.txt` 与纯合成数据自动化回归体系 |

---

## 第二部分：开源前起源与原型孵化史（2026-07 – 2026-10，本地历史留档）

> 以下记录追溯自 `v1.1.0` 公开发布前的本地原型仓库与早期项目归档，用于完整呈现界渡从零长成的真实脉络：

| 时间（北京时间） | 阶段 / 节点 | 当时是什么样子 & 发生了什么关键跃迁 |
| :--- | :--- | :--- |
| **`2026-07-19 – 07-20`** | 手工静态笔记萌芽 | 推进长期项目时首次担心长对话导致 AI 失忆，尝试用 Obsidian 建纯手工 Markdown 记忆库；很快发现裸笔记无法实时联动、换窗仍需人工投喂。 |
| **`2026-08-09` 晚** | 爆窗导火索 & 六层骨架落盘 | 长期对话触及上下文上限报错，手工迁移仅恢复约 60% 状态。当晚立项建立 `00_系统 / 01_当前状态 / 02_项目 / 03_知识 / 90_原始档案 / 99_收件箱` 六层结构，确立《知识库规则 V1》铁律：**一级原话永不因总结删除、新旧状态严格分层**。 |
| **`2026-08-10 11:08 – 13:33`** | **`Knowledge Bridge V1` 首个可运行原型** | 拒绝“先做纯文本搜索”的缩水方案，一步跑通 **`BAAI/bge-m3` 本地向量 + `LanceDB` + 关键词/向量/混合检索 + MCP 接口 + 第一代网页控制台**（本地原型提交 `2d71d57`、`53a4582`）。 |
| **`2026-08-12 – 08-13`** | **多端实接 & 正式定名「界渡」** | 首次通过 MCP 让第二个独立智能体（Hermes）真机连入读取记忆；同日弃用英文代号，正式定名 **「界渡」**——寓意在“私人知识域”与“外部智能域”边界之间完成双向摆渡（本地提交 `454d44b`）。 |
| **`2026-08-14 – 08-20`** | **治理与权限闭环成型（`Jiedu V1`）** | 打通「提炼 → 接受 → Diff 对比 → 最终确认 → Writer 落盘 → Undo 撤回」完整写入链（`9ac5150`），建立 L0 原始归档桥与细粒度 AI 协作权限层（`c1d06f8` – `f1e5546`）。 |
| **`2026-08-29 – 08-30`** | **独立产品形态大转折** | 摆脱“绑死单个 Obsidian 库”的早期形态，确立**“选任意普通文件夹一键初始化为 `.jiedu` 自包含工作区”**的独立本地知识基础设施方向（`workspace.json` 诞生）。 |
| **`2026-09-20 – 10-17`** | **体系收口与开源发布前验收** | 完成全历史决策复核；确立密码保护为“可选总门槛”；引入反断章取义切块与相邻窗口、AnyDoc/本地 OCR、可替换模型管家与 Tauri 桌面打包；完成 `rc.1`–`rc.6` 隔离宿主验收并清查公开源码，正式迈向 `v1.1.0` 开源。 |

---

## 第三部分：后续版本真实记录维护模板

每次发布新版时，随代码同步更新本文件并直接提交推送至 GitHub，由 **GitHub Commit + Release Tag** 自动留下不可篡改的正规时间记录：

```markdown
#### `v1.2.xx` · `YYYY-MM-DD HH:MM`（程序热更新 / 完整安装器）
- **GitHub 核验**：[Release `1.2.xx`](https://github.com/xiesjdyka/jiedu/releases/tag/1.2.xx) · Commit [`<short-hash>`](https://github.com/xiesjdyka/jiedu/commit/<short-hash>) · [更新说明](docs/changes-1.2.xx.md)
- **改前是什么样子**：简要说明之前存在的痛点、旧交互或能力缺口。
- **这次改成了什么样子**：具体落地的新能力、界面变化或性能提升。
- **涉及核心模块与验证边界**：列出关键模块及本次实测/隔离回归覆盖范围。
```
