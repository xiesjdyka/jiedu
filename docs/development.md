# 二次开发

## 开发环境

```powershell
pwsh -NoProfile -File scripts/setup.ps1 -PythonExecutable python
.\.venv312\Scripts\python.exe -m unittest discover -s tests
```

## 目录

```text
knowledge_bridge/   Python 核心后端（143 模块）、routes/（7 业务域路由子模块，含 __init__.py 共 8 文件，263 路由）、MCP、权限、本体、条件路由、官方导出导入与活体 Wiki
desktop/            Tauri 2 (Rust) 无边框一体化桌面外壳与安装包构建脚本
memory_compiler/    核心背景编译器（已全量脱敏，仅发布算法与 schema）
importers/          原始数据导入工具
static/             无框架 Web Console（6 份源码级双主题样式、18 份 JS、管家主壳体融合与透明诊断）
tests/              156 份隔离 fixture 与自动化回归测试套件（纯合成数据，CI 实跑 56 Python + 1 JS）
docs/               系统架构、设计哲学、API 与逐版变更文档
examples/           只读客户端示例
```

## 扩展入口

- 新检索策略 / 本体路由：从 `retrieval.py`、`passage_search.py`、`search_scopes.py` 与 `knowledge_entities.py` 扩展，保持作用域隔离与原始证据可追溯。
- 新 MCP 工具：在 `mcp_server.py` 注册，纳入对应的工具档位（`core` / `organizer` / `full`），并接入认证与权限审计门禁。
- 新 HTTP 路由：按业务域添加到 `knowledge_bridge/routes/` 对应子模块并在 `register(w)` 中挂载。
- 新客户端 / 来源采集器：实现只读 Adapter 并接入 `source_adapters.py` 与 `local_source_status.py`，传递稳定 `client_id`，保持 append-only、行级异常隔离与 provenance。
- 新前端页面 / 控件：复用 `static/app.js`、`static/client-state.js` 与 `static/ui-widgets.js` 的页面生命周期与同源状态，不触发索引或模型计算。

## 不变量

- 不把索引当作知识真相源。
- 不让 AI 直接应用正式知识变更。
- 不用摘要替换原始会话。
- 不通过 UI 绕过后端权限。
- 测试数据只能进入临时目录，不能进入真实 Vault、Session 或 `data/`。
- 零导入期静态路径冻结：模块内涉及工作区或本机数据目录的路径不得在 `import` 时写死，须通过 `workspace.py` 与 `_lazy_paths.lazy_paths` 动态解析（由 `tests/test_import_time_paths_guard.py` 零允许名单 AST 守卫强制检查）。
- 零公开仓隐私词回流与管家说明书同步：提交前须通过 `tests/test_product_help_current.py`（加盐 SHA-256 隐私防回流）及 `python -m knowledge_bridge.product_help --check` 核对 28 项说明书证据哈希。

## 测试与质量

```powershell
.\.venv312\Scripts\python.exe -m unittest discover -s tests
.\.venv312\Scripts\python.exe -m compileall -q knowledge_bridge
node --check static\app.js
git diff --check
```

涉及 Console 的修改还需在真实浏览器验证。涉及索引的修改必须分别记录 Markdown、Chunk、Vector、Embedding 和 UMAP 是否变化。

## 发布边界

发布包按冻结白名单 `public-source-files.txt` 与 `scripts/export_source.py` 导出源码、文档、隔离单元测试和模板；不得包含 `config.json`、`data/`、`logs/`、`backups/`、Vault、`90_原始档案`、模型、密钥或虚拟环境。

## 记忆编译器

`memory_compiler` 仅发布实现与 schema，不发布本机 records 文件。实验性编译入口需要调用者显式提供合成或自己授权的数据 `--records`；仓库不提供作者个人画像记录。

发布导出与 CI 步骤见 [首次发布清单](publishing.md)。不要在个人工作区里运行测试。
