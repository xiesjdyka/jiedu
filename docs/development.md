# 二次开发

## 开发环境

```powershell
pwsh -NoProfile -File scripts/setup.ps1 -PythonExecutable python
.\.venv312\Scripts\python.exe -m unittest discover -s tests
```

## 目录

```text
knowledge_bridge/   Python 核心后端（148 模块）、routes/（7 业务域路由子模块，含 __init__.py 共 8 文件，269 路由）、FTS5、热切工作区、四协议管家、冷仓附件、MCP 与活体 Wiki
desktop/            Tauri 2 (Rust) 1.3.0 无边框一体化桌面外壳（原生 Rust 版本校验、拖拽恢复与 8 项 cargo test）与安装包构建脚本
memory_compiler/    核心背景编译器（已全量脱敏，仅发布算法与 schema）
importers/          原始数据导入工具
static/             无框架 Web Console（6 份源码级双主题样式、18 份 JS `?v=b4-r9`、热切工作区、冷仓队列与空白区防误跳）
tests/              163 份隔离回归测试套件 + retrieval_eval.py（纯合成数据，CI 实跑 75 Python + 1 JS + product_help --check + 8 Rust）
docs/               系统架构、设计哲学、API 与逐版变更文档
examples/           只读客户端示例
```

## 扩展入口

- 新检索策略 / 本体与 FTS5 索引：从 `passage_index.py`、`retrieval.py`、`passage_search.py`、`search_scopes.py` 与 `knowledge_entities.py` 扩展，保持作用域隔离、单写者索引边界与原始证据可追溯。
- 工作区生命周期与热切换：新增工作区级缓存须使用 `(workspace_id, resolved_root)` 键并注册 `workspace.on_workspace_switch()`，避免污染 `workspace_switch.py` 7 阶段热切换隔离。
- 新管家协议或附件类型：在 `butler_protocols.py`、`butler_provider_presets.json` 或 `butler_documents.py` 扩展，保持凭据黑名单与隔离围栏不写正式知识。
- 新附件策略或采集器：遵守 `attachment_policy.py` 四道护栏与 CAS/冷仓边界，实现只读 Adapter 并接入 `source_adapters.py` 指数退避唤醒与 `local_source_status.py`，保持 append-only、行级异常隔离与 provenance。
- 新 MCP 工具：在 `mcp_server.py` 注册，纳入对应的工具档位（`core` / `organizer` / `full`），并接入认证、切库拦截（`_check_workspace_bound`）、脱敏与权限审计门禁。
- 新 HTTP 路由：按业务域添加到 `knowledge_bridge/routes/` 对应子模块并在 `register(w)` 中挂载。
- 新前端页面 / 控件：复用 `static/app.js`、`static/client-state.js` 与 `static/ui-widgets.js` 的页面生命周期与同源状态，切库时随 `resetWorkspaceViews()` 清理旧态，不触发索引或模型计算。

## 不变量

- 不把索引当作知识真相源。
- 不让 AI 直接应用正式知识变更。
- 不用摘要替换原始会话。
- 不通过 UI 绕过后端权限。
- 测试数据只能进入临时目录，不能进入真实 Vault、Session 或 `data/`。
- 零导入期静态路径冻结：模块内涉及工作区或本机数据目录的路径不得在 `import` 时写死，须通过 `workspace.py` 与 `_lazy_paths.lazy_paths` 动态解析（由 `tests/test_import_time_paths_guard.py` 零允许名单 AST 守卫强制检查）。
- 零公开仓隐私词回流与管家说明书单一来源 v2 同步：提交前须通过 `tests/test_product_help_current.py`（加盐 SHA-256 隐私防回流）及 `python -B -X utf8 -m knowledge_bridge.product_help --check`；若改动影响证据文件哈希，须显式复核后执行 `python -m knowledge_bridge.product_help --refresh-hashes --topic <id> --reviewed-at YYYY-MM-DD`。

## 测试与质量

```powershell
.\.venv312\Scripts\python.exe -m unittest discover -s tests
.\.venv312\Scripts\python.exe -B -X utf8 -m knowledge_bridge.product_help --check
.\.venv312\Scripts\python.exe -m compileall -q knowledge_bridge
node tests\test_client_status_frontend.js
cd desktop; cargo test --locked
git diff --check
```

涉及 Console 的修改还需在真实浏览器验证。涉及索引的修改必须分别记录 Markdown、Chunk、Vector、Embedding 和 UMAP 是否变化。

## 发布边界

发布包按冻结白名单 `public-source-files.txt` 与 `scripts/export_source.py` 导出源码、文档、隔离单元测试和模板；不得包含 `config.json`、`data/`、`logs/`、`backups/`、Vault、`90_原始档案`、模型、密钥或虚拟环境。

## 记忆编译器

`memory_compiler` 仅发布实现与 schema，不发布本机 records 文件。实验性编译入口需要调用者显式提供合成或自己授权的数据 `--records`；仓库不提供作者个人画像记录。

发布导出与 CI 步骤见 [首次发布清单](publishing.md)。不要在个人工作区里运行测试。
