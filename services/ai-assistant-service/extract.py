"""Text extraction per page: PDF (real pages), DOCX (explicit page breaks), TXT (form feeds or '--- Page N ---' markers)."""
import io
import re

from docx import Document
from docx.oxml.ns import qn
from pypdf import PdfReader

PAGE_MARKER = re.compile(r"^\s*-{2,}\s*page\s+\d+\s*-{2,}\s*$", re.IGNORECASE | re.MULTILINE)


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pdf(data: bytes) -> list[tuple[int, str]]:
    reader = PdfReader(io.BytesIO(data))
    return [(i, _clean(page.extract_text() or "")) for i, page in enumerate(reader.pages, start=1)]


def extract_docx(data: bytes) -> list[tuple[int, str]]:
    doc = Document(io.BytesIO(data))
    pages: list[list[str]] = [[]]
    for para in doc.paragraphs:
        if para.paragraph_format.page_break_before and pages[-1]:
            pages.append([])
        pages[-1].append(para.text)
        breaks = [br for br in para._p.iter(qn("w:br")) if br.get(qn("w:type")) == "page"]
        if breaks:
            pages.append([])
    for table in doc.tables:  # tables appended to the last page (fees tables etc.)
        for row in table.rows:
            pages[-1].append(" | ".join(cell.text.strip() for cell in row.cells))
    return [(i, _clean("\n".join(lines))) for i, lines in enumerate(pages, start=1) if _clean("\n".join(lines))]


def extract_txt(data: bytes) -> list[tuple[int, str]]:
    text = data.decode("utf-8-sig", errors="replace")
    parts = text.split("\f") if "\f" in text else PAGE_MARKER.split(text)
    pages = [_clean(p) for p in parts]
    return [(i, p) for i, p in enumerate([p for p in pages if p], start=1)]


def extract_pages(name: str, data: bytes) -> list[tuple[int, str]]:
    lower = name.lower()
    if lower.endswith(".pdf"):
        return extract_pdf(data)
    if lower.endswith(".docx"):
        return extract_docx(data)
    if lower.endswith(".txt"):
        return extract_txt(data)
    raise ValueError(f"Unsupported document type: {name}")
