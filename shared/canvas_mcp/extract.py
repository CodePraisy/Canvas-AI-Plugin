"""Turn file bytes / Canvas HTML into text the model can read."""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import PurePath

from bs4 import BeautifulSoup

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
TEXT_EXT = {".txt", ".md", ".py", ".java", ".c", ".cpp", ".h", ".js", ".ts", ".r", ".m", ".sql", ".json",
            ".xml", ".yaml", ".yml", ".tex", ".csv", ".tsv", ".ipynb", ".rtf", ".log", ".css", ".srt", ".vtt"}


def html_to_text(html: str | None) -> str:
    """Canvas rich-content HTML -> readable markdown-ish text, keeping links/embeds."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    for img in soup.find_all("img"):
        src = img.get("src") or ""
        img.replace_with(f"[image: {img.get('alt') or ''} {src}]")
    for fr in soup.find_all("iframe"):
        fr.replace_with(f"[embedded: {fr.get('title') or ''} {fr.get('src') or ''}]")
    for a in soup.find_all("a"):
        href = a.get("href")
        txt = a.get_text(" ", strip=True)
        if href and not href.startswith("#"):
            a.replace_with(f"[{txt}]({href})" if txt else href)
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("\n- ")
    for tag in soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "ul", "ol"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    for td in soup.find_all(["td", "th"]):
        td.insert_after(" | ")
    text = soup.get_text()
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def extract_links(html: str | None) -> list[str]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    urls = []
    for tag, attr in (("a", "href"), ("img", "src"), ("iframe", "src"), ("source", "src"), ("embed", "src")):
        for el in soup.find_all(tag):
            u = el.get(attr)
            if u and not u.startswith(("#", "mailto:", "javascript:", "data:")):
                urls.append(u)
    # Canvas also keeps the API endpoint of linked files in data-api-endpoint
    for el in soup.find_all(attrs={"data-api-endpoint": True}):
        urls.append(el["data-api-endpoint"])
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def kind_of(filename: str, content_type: str = "") -> str:
    ext = PurePath(filename.lower()).suffix
    ct = (content_type or "").lower()
    if ext == ".pdf" or "pdf" in ct:
        return "pdf"
    if ext in IMAGE_EXT or ct.startswith("image/"):
        return "image"
    if ext == ".docx":
        return "docx"
    if ext == ".pptx":
        return "pptx"
    if ext in (".xlsx", ".xlsm"):
        return "xlsx"
    if ext in (".html", ".htm") or "html" in ct:
        return "html"
    if ext in TEXT_EXT or ct.startswith("text/") or "json" in ct:
        return "text"
    if ext in (".doc", ".ppt", ".xls", ".pages", ".key", ".numbers"):
        return "legacy-office"
    return "binary"


def extract_text(data: bytes, filename: str, content_type: str = "") -> tuple[str, list[bytes]]:
    """Return (text, images). `images` holds raw PNG/JPEG bytes worth showing the model (images, scanned PDF pages)."""
    k = kind_of(filename, content_type)
    if k == "pdf":
        return _pdf(data)
    if k == "image":
        return f"[image file {filename}, {len(data)} bytes]", [data]
    if k == "docx":
        return _docx(data), []
    if k == "pptx":
        return _pptx(data), []
    if k == "xlsx":
        return _xlsx(data), []
    if k == "html":
        return html_to_text(data.decode("utf-8", "replace")), []
    if k == "text":
        txt = data.decode("utf-8", "replace")
        if filename.lower().endswith(".ipynb"):
            txt = _ipynb(txt)
        return txt, []
    if k == "legacy-office":
        return (f"[{filename}: legacy binary Office format; text extraction not supported. "
                "Use download to save it.]"), []
    # Unknown: try utf-8
    try:
        txt = data.decode("utf-8")
        if txt.count("\x00") == 0:
            return txt, []
    except UnicodeDecodeError:
        pass
    return f"[{filename}: binary file ({len(data)} bytes); no text extractor. Use download to save it.]", []


def _pdf(data: bytes) -> tuple[str, list[bytes]]:
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    parts, images = [], []
    for i, page in enumerate(doc, 1):
        t = page.get_text("text").strip()
        if len(t) < 20 and len(images) < 4:
            # Probably scanned / image-only: render so the model can look at it
            pix = page.get_pixmap(dpi=110)
            images.append(pix.tobytes("png"))
            t = t or "[page has no extractable text; rendered as image]"
        parts.append(f"--- Page {i} ---\n{t}")
    doc.close()
    return "\n\n".join(parts), images


def _docx(data: bytes) -> str:
    import docx

    d = docx.Document(io.BytesIO(data))
    out = []
    for p in d.paragraphs:
        if p.text.strip():
            style = (p.style.name or "").lower() if p.style is not None else ""
            prefix = "#" * int(style[-1]) + " " if style.startswith("heading") and style[-1:].isdigit() else ""
            out.append(prefix + p.text)
    for ti, table in enumerate(d.tables, 1):
        out.append(f"\n[Table {ti}]")
        for row in table.rows:
            out.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(out)


def _pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    out = []
    for i, slide in enumerate(prs.slides, 1):
        out.append(f"--- Slide {i} ---")
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                out.append(shape.text_frame.text)
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    out.append(" | ".join(c.text for c in row.cells))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            out.append("[Notes] " + slide.notes_slide.notes_text_frame.text)
    return "\n".join(out)


def _xlsx(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        out.append(f"--- Sheet: {ws.title} ---")
        buf = io.StringIO()
        w = csv.writer(buf)
        for row in ws.iter_rows(values_only=True):
            if any(v is not None for v in row):
                w.writerow(["" if v is None else v for v in row])
        out.append(buf.getvalue())
    wb.close()
    return "\n".join(out)


def _ipynb(txt: str) -> str:
    try:
        nb = json.loads(txt)
    except json.JSONDecodeError:
        return txt
    out = []
    for c in nb.get("cells", []):
        src = "".join(c.get("source", []))
        out.append(f"[{c.get('cell_type')}]\n{src}")
    return "\n\n".join(out)
