# 界渡 1.2.27 更新说明

- ChatGPT / Claude 官方导出包（`.zip`）无损导入：新增 `official_export_import.py` 解析导入底座及配套前端拖拽/路径一键导入界面（API 路由扩展至 263 项），支持预览与无损落盘至 `90_原始档案`；同步新增项目体检与归并重整两阶段提示词、`/api/wiki/guide` 透出及前端项目体检折叠板块，并加固 `TOOL` 角色边界防幻觉双保险。
- 隐私纵深安全与 MCP 权限加固：清零公开仓隐私词并建立加盐 SHA-256 防回流单测；封堵 MCP 4 处越权与审计缺口（含 `knowledge_wiki_status`），加固 `mcp_stdio` 透传与防劫持，`prompt_templates` 全面切换至 `knowledge_organize`，`writer_core.atomic` 统一复用 `replace_bytes`。
- 路径动态化（批次 1）与内置管家说明书焕新：新增 `_lazy_paths.py` 与 AST 守卫单测，落地 `workspace.py` 运行期指针与 `LOCAL_DATA_ROOT` 懒加载并完成 L 族 5 模块动态化；重写全部 28 项内置管家说明书并支持 EOL 无关哈希校验；隔离 3 处 `data/` 污染单测，CI 覆盖扩容至 55 个测试模块。
- 界面抛光与开源门面升级：抛光导航与次级按钮质感，修复候选状态胶囊拉伸并展示候选缺原话提示与待确认样式（静态资源更新至 `?v=b4-r4`）；新增 `llms.txt` 导航与 2 张 2880×1800 脱敏高清展示图并正式启用首页展示。

本次为轻量程序热更（`program-only`），保留现有桌面外壳（`1.2.23` Windows 10/11 无边框一体化标题栏外壳保持不变）。新用户或更早版本如需新版桌面外壳，可先安装 [1.2.23 完整安装器](https://github.com/xiesjdyka/jiedu/releases/download/1.2.23/Jiedu-1.2.23-windows-x64-setup.exe)，再在应用内检查更新至 `1.2.27`。
