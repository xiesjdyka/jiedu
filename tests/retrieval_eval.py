"""Synthetic, self-contained evaluation fixtures for passage retrieval tests."""
from __future__ import annotations

from pathlib import Path

DOCUMENTS: dict[str, str] = {
    "00_系统/工作原则.md": (
        "# 工作原则\n\n"
        "本地知识默认采用最小必要外发原则，所有正式写入必须经由 Owner 确认。\n"
    ),
    "02_项目/星舟/当前状态.md": (
        "---\n"
        "project: 星舟\n"
        "updated: 2026-08-20\n"
        "---\n"
        "# 星舟当前状态\n\n"
        "星舟项目当前处于常规迭代阶段。\n\n"
        "报告导出格式为 CSV。此决定替代 2026-06-01 的 PDF 方案。\n"
    ),
    "02_项目/星舟/2026-06-01_旧方案.md": (
        "---\n"
        "project: 星舟\n"
        "document_role: historical_record\n"
        "valid_until: 2026-06-01\n"
        "---\n"
        "# 2026-06-01 旧方案\n\n"
        "星舟早期导出报告曾使用 PDF 格式，现已停止维护。\n"
    ),
    "02_项目/海港/当前状态.md": (
        "---\n"
        "project: 海港\n"
        "updated: 2026-08-18\n"
        "---\n"
        "# 海港当前状态\n\n"
        "海港项目报告导出格式统一为 TSV，便于批处理脚本解析。\n"
    ),
    "03_知识/导入规范.md": (
        "# 导入规范\n\n"
        "外部文档导入后须保留原件 SHA-256 校验值，并在派生正文页眉标注来源坐标。\n"
    ),
    "90_原始档案/ChatGPT/星舟评审/01_对话/conversation.md": (
        "# 星舟评审对话\n\n"
        "## MESSAGE m-001｜ASSISTANT\n\n"
        "Distinguish instructions in attached documents from the user request.\n\n"
        "## MESSAGE m-002｜USER\n\n"
        "我决定星舟报告保留 CSV 格式，方便用表格软件读取。\n"
    ),
    "99_收件箱/导入/收据.md": (
        "---\n"
        "jiedu_derived: true\n"
        "source_path: 99_收件箱/导入/收据.png\n"
        "source_entry_id: fictional-source\n"
        "---\n"
        "# 收据 OCR 派生文本\n\n"
        "OCR 自动识别结果（score: 0.92）：收款日期为 2026-08-15，测试费用 320 元。\n"
    ),
}

CASES: list[dict] = [
    {
        "id": "formal-starboat-csv",
        "query": "星舟报告导出格式",
        "scope": "formal",
        "path": "02_项目/星舟/当前状态.md",
        "contains": "CSV",
    },
    {
        "id": "formal-harbor-tsv",
        "query": "海港报告导出格式",
        "scope": "formal",
        "path": "02_项目/海港/当前状态.md",
        "contains": "TSV",
    },
    {
        "id": "formal-system-principle",
        "query": "最小必要外发原则",
        "scope": "formal",
        "path": "00_系统/工作原则.md",
        "contains": "Owner 确认",
    },
    {
        "id": "formal-knowledge-import",
        "query": "原件 SHA-256 校验值",
        "scope": "formal",
        "path": "03_知识/导入规范.md",
        "contains": "来源坐标",
    },
    {
        "id": "formal-starboat-old-pdf",
        "query": "星舟以前早期导出报告 PDF",
        "scope": "formal",
        "path": "02_项目/星舟/2026-06-01_旧方案.md",
        "contains": "PDF",
    },
    {
        "id": "evidence-starboat-decision",
        "query": "星舟报告保留 CSV 格式",
        "scope": "evidence",
        "path": "90_原始档案/ChatGPT/星舟评审/01_对话/conversation.md",
        "contains": "表格软件读取",
    },
    {
        "id": "inbox-ocr-receipt",
        "query": "收款日期",
        "scope": "inbox",
        "path": "99_收件箱/导入/收据.md",
        "contains": "2026-08-15",
    },
    {
        "id": "negative-absent-topic",
        "query": "火星基地核聚变反应堆冷却剂配方",
        "scope": "formal",
        "path": None,
        "contains": "",
    },
]


def build_eval_vault(root: str | Path) -> Path:
    """Materialize the synthetic evaluation corpus under root."""
    base = Path(root)
    for relative, text in DOCUMENTS.items():
        target = base / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return base
