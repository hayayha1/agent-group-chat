"""Bounded local document text extraction; no macros, programs or embedded content run."""

from pathlib import Path
import zipfile
from xml.etree import ElementTree


MAX_FILE_BYTES = 20 * 1024 * 1024


def read_document(path, offset=0, limit=100000, start_line=None, end_line=None, line_numbers=False):
    next_offset = offset + limit
    path = Path(path)
    if not path.is_file():
        raise ValueError("目标不是可读取的文件")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("文件超过 20MB，请拆分后读取")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        parts, length = [], 0
        for page in reader.pages:
            text = page.extract_text() or ""
            parts.append(text)
            length += len(text) + 1
            if length > offset + limit:
                break
        text = "\n".join(parts)
        if not text.strip():
            raise ValueError("PDF 未包含可提取的文字，扫描件需要先进行 OCR")
    elif suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            member = archive.getinfo("word/document.xml")
            if member.file_size > MAX_FILE_BYTES:
                raise ValueError("文档解压后过大")
            root = ElementTree.fromstring(archive.read(member))
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        text = "\n".join("".join(p.itertext()) for p in root.iter(ns + "p"))
    else:
        try:
            if start_line is not None or end_line is not None or (line_numbers and offset == 0):
                if end_line is not None and end_line < (start_line or 1):
                    raise ValueError("end_line 必须不小于 start_line")
                lines = path.read_text(encoding="utf-8-sig").splitlines(True)
                selected, size = [], 0
                last = (start_line or 1) - 1
                for index in range((start_line or 1) - 1, min(end_line or len(lines), len(lines))):
                    value = (f"{index + 1}| " if line_numbers else "") + lines[index]
                    if size + len(value) > limit:
                        if not selected:
                            selected.append(value[:limit])
                            last = index
                        break
                    selected.append(value)
                    size += len(value)
                    last = index + 1
                content = "".join(selected)
                if last < len(lines):
                    content += f"\n[共 {len(lines)} 行；下一段 start_line={max(last + 1, start_line or 1)}；超长单行可用 offset/limit 分页]"
                return content
            with path.open(encoding="utf-8-sig") as source:
                # Character offsets, avoiding broken multibyte characters at page boundaries.
                source.read(offset)
                text = source.read(limit + 1)
            offset = 0
        except UnicodeError as exc:
            raise ValueError(
                "此文件不是 UTF-8 文本、PDF 或 DOCX；二进制文件可上传保存但不能直接提取文字"
            ) from exc
    page = text[offset : offset + limit]
    if len(text) > offset + limit:
        page += f"\n[内容已截断；下一段请将 offset 设为 {next_offset}]"
    return page
