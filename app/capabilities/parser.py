"""能力层：语料多格式解析（md / txt / docx / pdf）-> 统一纯文本。

各格式统一保留头部的 YAML frontmatter（--- key: value ---），由 rag.parse_frontmatter 提取
doc_title / publisher / year / source / license 等溯源元数据。
"""
from __future__ import annotations

import re
from pathlib import Path

SUPPORTED_SUFFIXES = (".md", ".txt", ".docx", ".pdf")


def _parse_docx(path: Path) -> str:
    """按文档顺序提取段落与表格；标题样式还原为 Markdown 标题供语义切分识别。"""
    from docx import Document

    doc = Document(str(path))
    lines: list[str] = []
    for block in doc.element.body.iterchildren():
        tag = block.tag.rsplit("}", 1)[-1]
        if tag == "p":
            from docx.text.paragraph import Paragraph

            para = Paragraph(block, doc)
            text = para.text.strip()
            if not text:
                continue
            style = (para.style.name or "").lower()
            if "heading 1" in style or "title" in style:
                lines.append(f"# {text}")
            elif "heading" in style:
                lines.append(f"## {text}")
            else:
                lines.append(text)
        elif tag == "tbl":
            from docx.table import Table

            table = Table(block, doc)
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n".join(lines)


def _parse_pdf(path: Path) -> str:
    """逐页抽取文本，去除页码与重复页眉页脚，还原常见中文标题层级。"""
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    lines: list[str] = []
    buf: list[str] = []
    meta_keys = ("---", "doc_id:", "doc_title:", "publisher:", "year:", "source:", "license:", "doc_type:")

    def flush() -> None:
        if not buf:
            return
        merged = "".join(buf).strip()
        merged = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", merged)
        lines.append(merged)
        buf.clear()

    for page in reader.pages:
        text = page.extract_text() or ""
        for raw in text.splitlines():
            line = re.sub(r"\s+", " ", raw).strip()
            if not line or re.fullmatch(r"[-\s]*\d+[-\s]*", line):
                continue
            # frontmatter 与显式 Markdown 标题必须逐行保留
            if line.startswith("## ") or line.startswith(meta_keys):
                flush()
                lines.append(line)
                continue
            # 中文编号标题（一、 / （一） / 1. ）还原为二级标题
            if re.match(r"^(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）|\d+[.、])\s*\S{2,40}$", line):
                flush()
                lines.append(f"## {line}")
            else:
                buf.append(line)
    flush()
    return "\n".join(lines)


def parse_document(path: Path) -> str:
    """读取任意受支持格式并输出统一文本（含 frontmatter）。"""
    suffix = path.suffix.lower()
    if suffix in (".md", ".txt"):
        return path.read_text(encoding="utf-8", errors="ignore")
    if suffix == ".docx":
        return _parse_docx(path)
    if suffix == ".pdf":
        return _parse_pdf(path)
    raise ValueError(f"unsupported corpus format: {suffix}")
