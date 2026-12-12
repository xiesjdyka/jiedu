# 界渡 1.2.25 更新说明

- 后端架构瘦身与路由模块化拆分：清理确认无引用的历史死文件（根 `knowledge_wiki.py`、`knowledge_bridge/workspace_migration.py` 并同步清理 `product_capabilities.json`），将 `knowledge_bridge/web.py` 按业务域拆分为 `knowledge_bridge/routes/` 下 8 个子模块，保持全部 260 项路由注册与 422 项顶层导出符号 100% 兼容。
- JSONL 与 Markdown 边界安全修复：新增 `durable_state.read_jsonl` 行迭代读取并收口全仓 JSONL 读取点，修复 `str.splitlines()` 误切 JSON 字符串内 Unicode 行分隔符（`U+0085`/`U+2028`/`U+2029`）的边界缺陷并保留坏行容错；强化 `writer_core.py` 的 ATX 标题与代码围栏边界解析并统一 `continuous_organization.py` 复用；强化演进历史页、`evolution_log` 与未入索引大文件的自动合流拦截。
- 前端样式与控件结构清理：将 20 层分散样式表重构归并为 6 份源码级样式表（`style.css`、`shell.css`、`home.css`、`knowledge.css`、`access.css`、`butler.css`），清零重复 ID 与死规则；拆出独立控件模块 `static/ui-widgets.js` 并彻底退役 `static/pages-studio.js`，修复管家下拉框挂载时序及三处交互盲区样式回归。

本次为轻量程序热更（`program-only`），保留现有桌面外壳（`1.2.23` Windows 10/11 无边框一体化标题栏外壳保持不变）。新用户或更早版本如需新版桌面外壳，可先安装 [1.2.23 完整安装器](https://github.com/xiesjdyka/jiedu/releases/download/1.2.23/Jiedu-1.2.23-windows-x64-setup.exe)，再在应用内检查更新至 `1.2.25`。
