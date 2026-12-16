import base64
import gc
import html
import io
import json
import math
import os
import re
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
import fitz  # PyMuPDF
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import Fit
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

# --- Configuration ---
STATIC_PDF_FILENAME = "combined_static.pdf"
INTERACTIVE_HTML_FILENAME = "combined_interactive.html"
STUDY_DAYS = 14
TOC_TITLE = "Table of Contents"
ADD_TITLE_BEFORE_FIRST_FILE = False  # Set to True to also add a separator page before file 1
SEPARATOR_FONT_SIZE = 36
TOC_FONT_SIZE = 11.5
PAGE_SIZE = letter  # Use landscape(letter) or A4 from reportlab.lib.pagesizes if preferred
PAGE_RENDER_DPI = 220  # Crisp slide quality; lower (e.g., 180) if HTML size is very large
IMAGE_FORMAT = "png"  # "png" for lossless sharpness, or "jpeg" for smaller HTML size
JPEG_QUALITY = 92


class CancelledError(Exception):
    """Raised when the user requests cancellation during generation."""


def natural_sort_key(filename: str):
    """Sorts filenames naturally so '2.pdf' comes before '10.pdf'."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", filename)
    ]


def open_pdf_reader_safe(file_path: str) -> PdfReader:
    """Opens a PDF with pypdf and attempts empty-password decryption if encrypted."""
    reader = PdfReader(file_path)
    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception:
            pass
    return reader


def assign_study_days(records: list[dict], total_days: int = STUDY_DAYS):
    """Distributes sections across `total_days` days based on page count."""
    total_pages = sum(r["page_count"] for r in records)
    if not records or total_pages <= 0:
        for idx, r in enumerate(records):
            r["study_day"] = min(idx + 1, total_days)
        return

    target_per_day = total_pages / total_days
    cumulative_pages = 0

    for r in records:
        cumulative_pages += r["page_count"]
        day = int(math.ceil(cumulative_pages / target_per_day))
        r["study_day"] = max(1, min(total_days, day))


def create_separator_page(title_text: str, page_size=PAGE_SIZE) -> tuple[PdfReader, tuple]:
    """Creates a separator page with a clickable '↑ Table of Contents' link."""
    packet = io.BytesIO()
    width, height = page_size
    c = canvas.Canvas(packet, pagesize=page_size)

    back_label = "↑ Table of Contents"
    back_font = "Helvetica-Bold"
    back_size = 10
    back_w = stringWidth(back_label, back_font, back_size)
    margin = 48
    back_x = width - margin - back_w
    back_y = height - 34

    c.setFont(back_font, back_size)
    c.setFillColor(HexColor("#1D4ED8"))
    c.drawString(back_x, back_y, back_label)
    back_rect = (back_x - 4, back_y - 3, width - margin + 4, back_y + back_size + 3)

    style = ParagraphStyle(
        name="TitleStyle",
        fontName="Helvetica-Bold",
        fontSize=SEPARATOR_FONT_SIZE,
        leading=SEPARATOR_FONT_SIZE * 1.25,
        alignment=TA_CENTER,
    )
    max_width = width - (2 * margin)
    p = Paragraph(title_text, style)
    _, text_height = p.wrap(max_width, height)

    x = margin
    y = (height - text_height) / 2
    p.drawOn(c, x, y)

    c.showPage()
    c.save()

    packet.seek(0)
    return PdfReader(packet), back_rect


def create_toc_page(entries: list[dict], study_days: int, page_size=PAGE_SIZE) -> tuple[PdfReader, list[dict]]:
    """Creates Page 1 with a static Table of Contents showing Day, page count, and page range."""
    packet = io.BytesIO()
    width, height = page_size
    c = canvas.Canvas(packet, pagesize=page_size)

    left_margin = 48
    right_margin = 48

    header_y = height - 56
    c.setFont("Helvetica-Bold", 20)
    c.setFillColor(HexColor("#111827"))
    c.drawString(left_margin, header_y, TOC_TITLE)

    total_pages = sum(e["page_count"] for e in entries)
    summary_str = f"{len(entries)} sections • {total_pages} pages • {study_days}-day plan"
    c.setFont("Helvetica", 10)
    c.setFillColor(HexColor("#6B7280"))
    c.drawRightString(width - right_margin, header_y + 4, summary_str)

    c.setStrokeColor(HexColor("#D1D5DB"))
    c.setLineWidth(1)
    c.line(left_margin, header_y - 10, width - right_margin, header_y - 10)

    top_y = header_y - 30
    bottom_margin = 40
    available_height = top_y - bottom_margin
    row_height = min(31.0, available_height / max(len(entries), 1))

    title_font = "Helvetica"
    day_font = "Helvetica-Bold"
    count_font = "Helvetica-Oblique"
    range_font = "Helvetica-Bold"

    title_color = HexColor("#1D4ED8")
    day_color = HexColor("#0F766E")
    count_color = HexColor("#6B7280")
    range_color = HexColor("#374151")

    max_range_w = max(
        (stringWidth(f"pp. {e['start_page']}–{e['end_page']}", range_font, TOC_FONT_SIZE) for e in entries),
        default=60,
    )
    max_count_w = max(
        (
            stringWidth(
                f"({e['page_count']} {'page' if e['page_count'] == 1 else 'pages'})",
                count_font,
                TOC_FONT_SIZE - 0.5,
            )
            for e in entries
        ),
        default=60,
    )
    max_day_w = max(
        (stringWidth(f"Day {e['study_day']}", day_font, TOC_FONT_SIZE - 0.5) for e in entries),
        default=42,
    )

    range_x = width - right_margin - max_range_w
    count_x = range_x - 14 - max_count_w
    day_x = count_x - 14 - max_day_w
    max_title_w = max(80.0, day_x - left_margin - 12)

    link_boxes = []
    current_y = top_y

    for entry in entries:
        label = entry["title"]
        page_count = entry["page_count"]
        start_p = entry["start_page"]
        end_p = entry["end_page"]

        day_str = f"Day {entry['study_day']}"
        count_str = f"({page_count} {'page' if page_count == 1 else 'pages'})"
        range_str = f"pp. {start_p}–{end_p}" if start_p != end_p else f"p. {start_p}"

        wrapped_lines = simpleSplit(label, title_font, TOC_FONT_SIZE, max_title_w)
        line_step = TOC_FONT_SIZE * 1.15
        first_line_y = current_y - TOC_FONT_SIZE * 0.78

        c.setFont(title_font, TOC_FONT_SIZE)
        c.setFillColor(title_color)
        for line_idx, line_text in enumerate(wrapped_lines):
            c.drawString(left_margin, first_line_y - (line_idx * line_step), line_text)

        c.setFont(day_font, TOC_FONT_SIZE - 0.5)
        c.setFillColor(day_color)
        c.drawString(day_x, first_line_y, day_str)

        c.setFont(count_font, TOC_FONT_SIZE - 0.5)
        c.setFillColor(count_color)
        c.drawString(count_x, first_line_y, count_str)

        c.setFont(range_font, TOC_FONT_SIZE)
        c.setFillColor(range_color)
        c.drawRightString(width - right_margin, first_line_y, range_str)

        text_block_height = max(TOC_FONT_SIZE * 1.15, len(wrapped_lines) * line_step)
        rect_y_bottom = first_line_y - ((len(wrapped_lines) - 1) * line_step) - 2
        rect_y_top = first_line_y + text_block_height - 2

        link_boxes.append({
            "target_page_0idx": entry["target_page_0idx"],
            "rect": (left_margin, rect_y_bottom, width - right_margin, rect_y_top),
        })

        current_y -= row_height

    c.showPage()
    c.save()

    packet.seek(0)
    return PdfReader(packet), link_boxes


def _atomic_replace(temp_path: str, final_path: str):
    """Replaces `final_path` with `temp_path` safely, cleaning up temp file on failure."""
    try:
        os.replace(temp_path, final_path)
    except Exception:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass
        raise


def build_static_pdf(output_path: str, file_records: list[dict], toc_entries: list[dict], study_days: int, cancel_event=None):
    """Generates the static merged PDF atomically via a temporary file."""
    toc_reader, link_boxes = create_toc_page(toc_entries, study_days=study_days, page_size=PAGE_SIZE)

    writer = PdfWriter()
    writer.add_page(toc_reader.pages[0])

    for box in link_boxes:
        annotation = Link(
            rect=box["rect"],
            target_page_index=box["target_page_0idx"],
            fit=Fit.fit(),
            border=[0, 0, 0],
        )
        writer.add_annotation(page_number=0, annotation=annotation)

    for record in file_records:
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Operation cancelled by user.")

        if record["has_separator"]:
            sep_reader, back_rect = create_separator_page(record["display_name"], page_size=PAGE_SIZE)
            sep_page_0idx = len(writer.pages)
            writer.add_page(sep_reader.pages[0])

            back_annot = Link(
                rect=back_rect,
                target_page_index=0,
                fit=Fit.fit(),
                border=[0, 0, 0],
            )
            writer.add_annotation(page_number=sep_page_0idx, annotation=back_annot)

        writer.append(record["file_path"])
        writer.add_outline_item(record["display_name"], page_number=record["jump_target_idx"])

    out_dir = os.path.dirname(output_path)
    fd, temp_path = tempfile.mkstemp(prefix=".tmp_static_", suffix=".pdf", dir=out_dir)
    os.close(fd)

    try:
        with open(temp_path, "wb") as out_file:
            writer.write(out_file)
        _atomic_replace(temp_path, output_path)
    finally:
        del writer
        gc.collect()


def build_hotspot_overlays(page: fitz.Page, total_pages: int) -> str:
    """Extracts internal page links and external URIs from a PDF page as clickable HTML hotspots."""
    page_rect = page.rect
    if page_rect.width <= 0 or page_rect.height <= 0:
        return ""

    hotspots = []
    for lnk in page.get_links():
        r = lnk.get("from")
        if not r or r.is_empty or r.is_infinite:
            continue

        left_pct = max(0.0, ((r.x0 - page_rect.x0) / page_rect.width) * 100.0)
        top_pct = max(0.0, ((r.y0 - page_rect.y0) / page_rect.height) * 100.0)
        width_pct = max(0.2, (r.width / page_rect.width) * 100.0)
        height_pct = max(0.2, (r.height / page_rect.height) * 100.0)

        style = (
            f"left:{left_pct:.3f}%;top:{top_pct:.3f}%;"
            f"width:{width_pct:.3f}%;height:{height_pct:.3f}%;"
        )

        dest_page_0idx = lnk.get("page", -1)
        if isinstance(dest_page_0idx, int) and 0 <= dest_page_0idx < total_pages:
            dest_page = dest_page_0idx + 1
            hotspots.append(
                f'<a class="pdf-hotspot" style="{style}" '
                f'href="#page-{dest_page}" '
                f'onclick="event.preventDefault(); jumpToPage({dest_page});" '
                f'title="Jump to Page {dest_page}"></a>'
            )
        elif lnk.get("uri"):
            uri = lnk["uri"]
            if uri.lower().startswith(("http://", "https://", "mailto:")):
                safe_uri = html.escape(uri, quote=True)
                hotspots.append(
                    f'<a class="pdf-hotspot" style="{style}" '
                    f'href="{safe_uri}" target="_blank" rel="noopener noreferrer" '
                    f'title="{safe_uri}"></a>'
                )

    return "\n".join(hotspots)


def render_pdf_pages_to_html_blocks(
    static_pdf_path: str,
    file_records: list[dict],
    progress_cb=None,
    cancel_event=None,
) -> tuple[str, int]:
    """Renders every page of `static_pdf_path` into HTML blocks with bounded memory usage."""
    jump_to_section = {}
    for idx, r in enumerate(file_records):
        jump_to_section.setdefault(r["jump_target_idx"] + 1, []).append((idx + 1, r["display_name"]))

    doc = fitz.open(static_pdf_path)
    try:
        total_pages = len(doc)
        safe_dpi = max(72, min(400, int(PAGE_RENDER_DPI)))
        zoom = safe_dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)

        fmt = IMAGE_FORMAT.lower()
        if fmt not in {"png", "jpeg", "jpg"}:
            fmt = "png"
        mime_type = "image/jpeg" if fmt in {"jpeg", "jpg"} else "image/png"
        fitz_fmt = "jpeg" if fmt in {"jpeg", "jpg"} else "png"

        blocks = []
        for page_idx in range(total_pages):
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Operation cancelled by user.")

            page_num = page_idx + 1
            if progress_cb and (page_num == 1 or page_num % 10 == 0 or page_num == total_pages):
                progress_cb(f"Rendering page {page_num} of {total_pages} for HTML...")

            page = doc[page_idx]
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            try:
                if fitz_fmt == "jpeg":
                    img_bytes = pix.tobytes("jpeg", jpg_quality=JPEG_QUALITY)
                else:
                    img_bytes = pix.tobytes("png")
            finally:
                del pix

            img_b64 = base64.b64encode(img_bytes).decode("ascii")
            del img_bytes

            hotspots_html = build_hotspot_overlays(page, total_pages)

            sec_tags = ""
            if page_num in jump_to_section:
                pills = "".join(
                    f'<span class="page-sec-pill">#{sec_i}: {html.escape(sec_name)}</span>'
                    for sec_i, sec_name in jump_to_section[page_num]
                )
                sec_tags = f'<div class="page-sec-bar">{pills}</div>'

            header_note = "Page 1 • Table of Contents" if page_num == 1 else f"Page {page_num} of {total_pages}"

            blocks.append(
                f"""
      <section id="page-{page_num}" class="pdf-page-block" data-page="{page_num}">
        <div class="pdf-page-meta">
          <span>{html.escape(header_note)}</span>
          <button type="button" class="mini-btn" onclick="jumpToPage(1)">↑ Page 1 (TOC)</button>
        </div>
        {sec_tags}
        <div class="page-canvas-wrap">
          <img src="data:{mime_type};base64,{img_b64}" alt="Page {page_num}" />
          {hotspots_html}
        </div>
      </section>
                """.strip()
            )
            del img_b64

            if page_num % 50 == 0:
                gc.collect()

        return "\n".join(blocks), total_pages
    finally:
        doc.close()
        gc.collect()


def build_interactive_html(
    output_path: str,
    file_records: list[dict],
    static_pdf_path: str,
    study_days: int,
    progress_cb=None,
    cancel_event=None,
):
    """Generates a single self-contained HTML file with all pages embedded and interactive controls."""
    content_pages = sum(r["page_count"] for r in file_records)
    avg_daily = content_pages / study_days if content_pages else 0

    sections_payload = [
        {
            "id": f"sec-{idx + 1}",
            "index": idx + 1,
            "title": r["display_name"],
            "page_count": r["page_count"],
            "start_page": r["start_page"],
            "end_page": r["end_page"],
            "jump_page": r["jump_target_idx"] + 1,
            "study_day": r["study_day"],
        }
        for idx, r in enumerate(file_records)
    ]

    days_payload = []
    for day_num in range(1, study_days + 1):
        day_secs = [s for s in sections_payload if s["study_day"] == day_num]
        day_pages = sum(s["page_count"] for s in day_secs)
        days_payload.append({
            "day": day_num,
            "pages": day_pages,
            "sections": day_secs,
        })

    rendered_pages_html, combined_total_pages = render_pdf_pages_to_html_blocks(
        static_pdf_path, file_records, progress_cb=progress_cb, cancel_event=cancel_event
    )

    if cancel_event and cancel_event.is_set():
        raise CancelledError("Operation cancelled by user.")

    if progress_cb:
        progress_cb("Writing interactive HTML file...")

    sections_json = json.dumps(sections_payload)
    days_json = json.dumps(days_payload)
    safe_title = html.escape(f"Interactive Study Guide ({study_days}-Day Plan)")

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    :root {{
      --stream-bg: #16241d;
      --menu-bg: #0b2219;
      --menu-surface: #123226;
      --menu-card: #173d2e;
      --menu-border: #255843;
      --text-warm: #fbbf24;
      --text-amber: #f59e0b;
      --text-soft: #fde68a;
      --text-dim: #a7c4b5;
      --done-bg: #1b4332;
      --done-border: #38b000;
    }}

    * {{ box-sizing: border-box; }}

    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--stream-bg);
      color: var(--text-warm);
      height: 100vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }}

    .topbar {{
      background: var(--menu-bg);
      color: var(--text-warm);
      padding: 10px 16px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      border-bottom: 1px solid var(--menu-border);
      z-index: 20;
    }}

    .topbar-left {{
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }}

    .topbar-title {{
      font-weight: 700;
      font-size: 0.96rem;
      color: var(--text-warm);
    }}

    .progress-wrap {{
      display: flex;
      align-items: center;
      gap: 10px;
    }}

    .progress-track {{
      width: 180px;
      height: 11px;
      background: var(--menu-surface);
      border: 1px solid var(--menu-border);
      border-radius: 999px;
      overflow: hidden;
    }}

    .progress-fill {{
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, #f59e0b, #fde047);
      transition: width 0.2s ease;
    }}

    .progress-text {{
      font-size: 0.85rem;
      color: var(--text-soft);
      white-space: nowrap;
      font-weight: 600;
    }}

    .topbar button {{
      font: inherit;
      font-size: 0.84rem;
      font-weight: 600;
      border-radius: 7px;
      border: 1px solid var(--menu-border);
      background: var(--menu-card);
      color: var(--text-warm);
      padding: 5px 10px;
      cursor: pointer;
    }}

    .topbar button:hover {{
      background: var(--menu-surface);
      color: var(--text-soft);
    }}

    .workspace {{
      display: flex;
      flex: 1;
      min-height: 0;
    }}

    .panel {{
      width: 415px;
      max-width: 48vw;
      background: var(--menu-bg);
      color: var(--text-warm);
      border-right: 1px solid var(--menu-border);
      display: flex;
      flex-direction: column;
      min-height: 0;
    }}

    .panel.collapsed {{
      display: none;
    }}

    .panel-top {{
      padding: 12px 14px;
      background: var(--menu-surface);
      border-bottom: 1px solid var(--menu-border);
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}

    .tabs {{
      display: flex;
      gap: 6px;
    }}

    .tabs button {{
      flex: 1;
      font: inherit;
      font-size: 0.85rem;
      font-weight: 700;
      padding: 7px 10px;
      border-radius: 8px;
      border: 1px solid var(--menu-border);
      background: var(--menu-bg);
      color: var(--text-amber);
      cursor: pointer;
    }}

    .tabs button.active {{
      background: #f59e0b;
      color: #091a13;
      border-color: #fbbf24;
    }}

    .filters {{
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }}

    .filters select, .filters button {{
      font: inherit;
      font-size: 0.8rem;
      font-weight: 600;
      padding: 5px 8px;
      border-radius: 7px;
      border: 1px solid var(--menu-border);
      background: var(--menu-bg);
      color: var(--text-warm);
      cursor: pointer;
    }}

    .filters select option {{
      background: var(--menu-bg);
      color: var(--text-warm);
    }}

    .panel-scroll {{
      flex: 1;
      overflow-y: auto;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}

    .sec-card {{
      background: var(--menu-card);
      border: 1px solid var(--menu-border);
      border-radius: 10px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }}

    .sec-card.done {{
      background: var(--done-bg);
      border-color: var(--done-border);
    }}

    .sec-row {{
      display: flex;
      align-items: flex-start;
      gap: 9px;
    }}

    .sec-row input[type="checkbox"] {{
      width: 17px;
      height: 17px;
      margin-top: 2px;
      accent-color: #f59e0b;
      cursor: pointer;
      flex-shrink: 0;
    }}

    .sec-link-btn {{
      font: inherit;
      font-size: 0.9rem;
      font-weight: 700;
      color: var(--text-warm);
      background: none;
      border: none;
      padding: 0;
      text-align: left;
      cursor: pointer;
    }}

    .sec-link-btn:hover {{
      color: var(--text-soft);
      text-decoration: underline;
    }}

    .sec-card.done .sec-link-btn {{
      color: var(--text-dim);
      text-decoration: line-through;
    }}

    .sec-sub {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
      padding-left: 26px;
      font-size: 0.76rem;
    }}

    .badges {{
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
    }}

    .badge {{
      padding: 2px 7px;
      border-radius: 999px;
      font-weight: 700;
      border: 1px solid transparent;
    }}

    .b-day {{
      background: rgba(245, 158, 11, 0.16);
      color: #fcd34d;
      border-color: rgba(245, 158, 11, 0.35);
    }}

    .b-pages {{
      background: rgba(253, 230, 138, 0.12);
      color: #fde68a;
      border-color: rgba(253, 230, 138, 0.25);
    }}

    .b-range {{
      background: rgba(251, 191, 36, 0.2);
      color: #fbbf24;
      border-color: rgba(251, 191, 36, 0.4);
    }}

    .jump-btn {{
      font: inherit;
      font-size: 0.76rem;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 6px;
      border: 1px solid #d97706;
      background: rgba(245, 158, 11, 0.18);
      color: var(--text-warm);
      cursor: pointer;
    }}

    .jump-btn:hover {{
      background: #f59e0b;
      color: #091a13;
    }}

    .day-card {{
      background: var(--menu-card);
      border: 1px solid var(--menu-border);
      border-radius: 10px;
      padding: 10px 12px;
      color: var(--text-warm);
    }}

    .day-card.done-day {{
      background: var(--done-bg);
      border-color: var(--done-border);
    }}

    .day-hdr {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 700;
      font-size: 0.88rem;
      margin-bottom: 6px;
      color: var(--text-warm);
    }}

    .day-list {{
      list-style: none;
      margin: 0;
      padding: 0;
      font-size: 0.82rem;
    }}

    .day-list li {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      padding: 4px 0;
      border-top: 1px dashed var(--menu-border);
    }}

    .day-list input[type="checkbox"] {{
      accent-color: #f59e0b;
      cursor: pointer;
    }}

    .doc-stream {{
      flex: 1;
      overflow-y: auto;
      scroll-behavior: auto;
      padding: 22px 18px 80px;
      background: var(--stream-bg);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 20px;
    }}

    .pdf-page-block {{
      background: #ffffff;
      border-radius: 10px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
      padding: 12px;
      max-width: 960px;
      width: 100%;
      scroll-margin-top: 12px;
    }}

    .pdf-page-meta {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.8rem;
      font-weight: 700;
      color: #143628;
      margin-bottom: 8px;
    }}

    .mini-btn {{
      font: inherit;
      font-size: 0.76rem;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 6px;
      border: 1px solid #1e4d3b;
      background: #0d281e;
      color: #fbbf24;
      cursor: pointer;
    }}

    .mini-btn:hover {{
      background: #174232;
    }}

    .page-sec-bar {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 8px;
    }}

    .page-sec-pill {{
      background: #0d281e;
      color: #fbbf24;
      border: 1px solid #255843;
      font-size: 0.78rem;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: 999px;
    }}

    .page-canvas-wrap {{
      position: relative;
      width: 100%;
    }}

    .page-canvas-wrap img {{
      display: block;
      width: 100%;
      height: auto;
      border-radius: 4px;
    }}

    .pdf-hotspot {{
      position: absolute;
      cursor: pointer;
      border-radius: 2px;
      transition: background-color 0.12s ease, outline-color 0.12s ease;
    }}

    .pdf-hotspot:hover {{
      background-color: rgba(245, 158, 11, 0.18);
      outline: 1.5px solid rgba(217, 119, 6, 0.7);
    }}

    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
  <div class="topbar">
    <div class="topbar-left">
      <button type="button" onclick="togglePanel()">☰ TOC &amp; Tracker</button>
      <span class="topbar-title">{len(file_records)} Sections • {content_pages} Content Pages ({combined_total_pages} Total PDF Pages)</span>
      <div class="progress-wrap">
        <div class="progress-track">
          <div id="progress-fill" class="progress-fill"></div>
        </div>
        <span id="progress-text" class="progress-text">0% (0/{content_pages}p)</span>
      </div>
    </div>
    <div>
      <button type="button" onclick="jumpToPage(1)">Jump to Page 1 (TOC)</button>
    </div>
  </div>

  <div class="workspace">
    <aside id="panel" class="panel">
      <div class="panel-top">
        <div class="tabs">
          <button id="tab-sections" type="button" class="active" onclick="switchTab('sections')">Table of Contents</button>
          <button id="tab-schedule" type="button" onclick="switchTab('schedule')">{study_days}-Day Plan (~{avg_daily:.0f}p/d)</button>
        </div>
        <div class="filters">
          <select id="day-filter" onchange="renderSections()">
            <option value="all">All Days</option>
          </select>
          <select id="status-filter" onchange="renderSections()">
            <option value="all">All Status</option>
            <option value="todo">Remaining</option>
            <option value="done">Completed</option>
          </select>
          <button type="button" onclick="resetProgress()">Reset</button>
        </div>
      </div>

      <div id="view-sections" class="panel-scroll"></div>
      <div id="view-schedule" class="panel-scroll hidden"></div>
    </aside>

    <main id="doc-stream" class="doc-stream">
      {rendered_pages_html}
    </main>
  </div>

  <script>
    const SECTIONS = {sections_json};
    const DAYS = {days_json};
    const STORAGE_KEY = "single_html_stream_full_interactive_" + {json.dumps(str(combined_total_pages) + "_" + str(len(file_records)))};

    let completedIds = new Set(JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]"));

    function jumpToPage(pageNum) {{
      const stream = document.getElementById("doc-stream");
      const el = document.getElementById(`page-${{pageNum}}`);
      if (!stream || !el) return;

      const streamRect = stream.getBoundingClientRect();
      const elRect = el.getBoundingClientRect();
      const targetTop = stream.scrollTop + (elRect.top - streamRect.top) - 12;

      stream.scrollTo({{ top: Math.max(0, targetTop), behavior: "auto" }});
      requestAnimationFrame(() => {{
        const updatedElRect = el.getBoundingClientRect();
        const updatedStreamRect = stream.getBoundingClientRect();
        const delta = updatedElRect.top - updatedStreamRect.top - 12;
        if (Math.abs(delta) > 1) {{
          stream.scrollTop = Math.max(0, stream.scrollTop + delta);
        }}
      }});
    }}

    function saveProgress() {{
      try {{
        localStorage.setItem(STORAGE_KEY, JSON.stringify([...completedIds]));
      }} catch (e) {{}}
      updateProgress();
      renderSections();
      renderSchedule();
    }}

    function toggleSection(id) {{
      if (completedIds.has(id)) completedIds.delete(id);
      else completedIds.add(id);
      saveProgress();
    }}

    function resetProgress() {{
      if (!confirm("Reset all checked sections?")) return;
      completedIds.clear();
      saveProgress();
    }}

    function updateProgress() {{
      const totalPages = SECTIONS.reduce((acc, s) => acc + s.page_count, 0);
      const donePages = SECTIONS.filter(s => completedIds.has(s.id)).reduce((acc, s) => acc + s.page_count, 0);
      const doneSecs = SECTIONS.filter(s => completedIds.has(s.id)).length;
      const pct = totalPages > 0 ? Math.round((donePages / totalPages) * 100) : 0;

      document.getElementById("progress-fill").style.width = pct + "%";
      document.getElementById("progress-text").textContent =
        `${{pct}}% (${{donePages}}/${{totalPages}}p • ${{doneSecs}}/${{SECTIONS.length}} sec)`;
    }}

    function togglePanel() {{
      document.getElementById("panel").classList.toggle("collapsed");
    }}

    function switchTab(tab) {{
      const secEl = document.getElementById("view-sections");
      const schEl = document.getElementById("view-schedule");
      const tSec = document.getElementById("tab-sections");
      const tSch = document.getElementById("tab-schedule");

      if (tab === "sections") {{
        secEl.classList.remove("hidden");
        schEl.classList.add("hidden");
        tSec.classList.add("active");
        tSch.classList.remove("active");
      }} else {{
        secEl.classList.add("hidden");
        schEl.classList.remove("hidden");
        tSch.classList.add("active");
        tSec.classList.remove("active");
      }}
    }}

    function populateDayFilter() {{
      const sel = document.getElementById("day-filter");
      for (let d = 1; d <= DAYS.length; d++) {{
        const opt = document.createElement("option");
        opt.value = String(d);
        opt.textContent = `Day ${{d}}`;
        sel.appendChild(opt);
      }}
    }}

    function formatRange(s) {{
      return s.start_page === s.end_page ? `p. ${{s.start_page}}` : `pp. ${{s.start_page}}–${{s.end_page}}`;
    }}

    function escapeHtml(str) {{
      const div = document.createElement("div");
      div.textContent = str;
      return div.innerHTML;
    }}

    function renderSections() {{
      const dayFilter = document.getElementById("day-filter").value;
      const statusFilter = document.getElementById("status-filter").value;
      const container = document.getElementById("view-sections");
      container.innerHTML = "";

      const list = SECTIONS.filter(s => {{
        const okDay = dayFilter === "all" || String(s.study_day) === dayFilter;
        const done = completedIds.has(s.id);
        const okStatus = statusFilter === "all" || (statusFilter === "done" && done) || (statusFilter === "todo" && !done);
        return okDay && okStatus;
      }});

      for (const s of list) {{
        const done = completedIds.has(s.id);
        const card = document.createElement("div");
        card.className = "sec-card" + (done ? " done" : "");

        card.innerHTML = `
          <div class="sec-row">
            <input type="checkbox" ${{done ? "checked" : ""}} onchange="toggleSection('${{s.id}}')" />
            <button type="button" class="sec-link-btn" onclick="jumpToPage(${{s.jump_page}})">${{escapeHtml(s.title)}}</button>
          </div>
          <div class="sec-sub">
            <div class="badges">
              <span class="badge b-day">Day ${{s.study_day}}</span>
              <span class="badge b-pages">${{s.page_count}}p</span>
              <span class="badge b-range">${{formatRange(s)}}</span>
            </div>
            <button type="button" class="jump-btn" onclick="jumpToPage(${{s.jump_page}})">p. ${{s.jump_page}}</button>
          </div>
        `;
        container.appendChild(card);
      }}
    }}

    function renderSchedule() {{
      const container = document.getElementById("view-schedule");
      container.innerHTML = "";

      for (const d of DAYS) {{
        const allDone = d.sections.length > 0 && d.sections.every(s => completedIds.has(s.id));
        const box = document.createElement("div");
        box.className = "day-card" + (allDone ? " done-day" : "");

        const items = d.sections.length === 0
          ? '<div style="color:var(--text-dim); font-style:italic; font-size:0.8rem;">Buffer / Review day</div>'
          : '<ul class="day-list">' + d.sections.map(s => {{
              const checked = completedIds.has(s.id) ? "checked" : "";
              return `
                <li>
                  <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
                    <input type="checkbox" style="width:15px; height:15px;" ${{checked}} onchange="toggleSection('${{s.id}}')" />
                    <span style="cursor:pointer; color:var(--text-warm);" onclick="jumpToPage(${{s.jump_page}})">${{escapeHtml(s.title)}}</span>
                  </label>
                  <span style="color:var(--text-soft);">${{s.page_count}}p</span>
                </li>
              `;
            }}).join("") + "</ul>";

        box.innerHTML = `
          <div class="day-hdr">
            <span>Day ${{d.day}}</span>
            <span class="badge b-pages">${{d.pages}} pages</span>
          </div>
          ${{items}}
        `;
        container.appendChild(box);
      }}
    }}

    populateDayFilter();
    updateProgress();
    renderSections();
    renderSchedule();
  </script>
</body>
</html>
"""

    out_dir = os.path.dirname(output_path)
    fd, temp_path = tempfile.mkstemp(prefix=".tmp_study_", suffix=".html", dir=out_dir)
    os.close(fd)

    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        _atomic_replace(temp_path, output_path)
    finally:
        del html_content
        del rendered_pages_html
        gc.collect()


def run_merge_pipeline(
    pdf_paths: list[str],
    output_dir: str,
    study_days: int = STUDY_DAYS,
    progress_cb=None,
    cancel_event=None,
):
    """Runs the static PDF + interactive HTML generation pipeline with fault tolerance."""
    clean_paths = []
    seen = set()
    for p in pdf_paths:
        norm = os.path.abspath(p)
        if norm.lower().endswith(".pdf") and os.path.isfile(norm) and norm not in seen:
            base = os.path.basename(norm)
            if base not in {STATIC_PDF_FILENAME, INTERACTIVE_HTML_FILENAME, "combined_output.pdf"}:
                seen.add(norm)
                clean_paths.append(norm)

    if not clean_paths:
        raise ValueError("No valid PDF files selected.")

    clean_paths.sort(key=lambda p: natural_sort_key(os.path.basename(p)))
    os.makedirs(output_dir, exist_ok=True)

    if progress_cb:
        progress_cb("Inspecting page counts and calculating schedule...")

    current_page_0idx = 1
    file_records = []
    skipped_files = []

    for file_path in clean_paths:
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Operation cancelled by user.")

        filename = os.path.basename(file_path)
        try:
            reader = open_pdf_reader_safe(file_path)
            page_count = len(reader.pages)
            del reader
            if page_count <= 0:
                skipped_files.append(f"{filename} (0 pages)")
                continue
        except Exception as exc:
            skipped_files.append(f"{filename} ({exc})")
            continue

        display_name = os.path.splitext(filename)[0]
        index = len(file_records)

        has_separator = (index > 0) or ADD_TITLE_BEFORE_FIRST_FILE
        separator_page_0idx = None
        if has_separator:
            separator_page_0idx = current_page_0idx
            current_page_0idx += 1

        content_start_0idx = current_page_0idx
        content_end_0idx = content_start_0idx + max(page_count - 1, 0)
        jump_target_0idx = separator_page_0idx if separator_page_0idx is not None else content_start_0idx

        file_records.append({
            "filename": filename,
            "display_name": display_name,
            "file_path": file_path,
            "page_count": page_count,
            "has_separator": has_separator,
            "jump_target_idx": jump_target_0idx,
            "start_page": content_start_0idx + 1,
            "end_page": content_end_0idx + 1,
        })

        current_page_0idx += page_count

    if not file_records:
        raise ValueError("None of the selected PDFs could be read cleanly.")

    assign_study_days(file_records, total_days=study_days)

    toc_entries = [
        {
            "title": r["display_name"],
            "page_count": r["page_count"],
            "start_page": r["start_page"],
            "end_page": r["end_page"],
            "study_day": r["study_day"],
            "target_page_0idx": r["jump_target_idx"],
        }
        for r in file_records
    ]

    static_pdf_path = os.path.join(output_dir, STATIC_PDF_FILENAME)
    html_path = os.path.join(output_dir, INTERACTIVE_HTML_FILENAME)

    if progress_cb:
        progress_cb(f"Building {STATIC_PDF_FILENAME}...")
    build_static_pdf(
        static_pdf_path,
        file_records,
        toc_entries,
        study_days=study_days,
        cancel_event=cancel_event,
    )

    build_interactive_html(
        html_path,
        file_records,
        static_pdf_path,
        study_days=study_days,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )

    return static_pdf_path, html_path, len(file_records), skipped_files


class MergerGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("PDF Study Merger (Static PDF + Interactive HTML)")
        self.root.geometry("690x510")
        self.root.minsize(590, 430)
        self.root.configure(bg="#0b2219")

        self.selected_files: list[str] = []
        self.output_dir_var = tk.StringVar(value="")
        self.days_var = tk.StringVar(value=str(STUDY_DAYS))
        self.status_var = tk.StringVar(
            value="Drag & drop PDFs here or click 'Select PDFs' to begin."
            if HAS_DND
            else "Click 'Select PDFs' to choose multiple PDF files."
        )
        self._cancel_event = threading.Event()
        self._worker_thread = None

        self._build_ui()

    def _build_ui(self):
        bg = "#0b2219"
        surface = "#123226"
        card = "#173d2e"
        border = "#255843"
        warm = "#fbbf24"
        soft = "#fde68a"

        header = tk.Frame(self.root, bg=surface, padx=16, pady=12, highlightthickness=1, highlightbackground=border)
        header.pack(fill="x", padx=12, pady=(12, 8))

        tk.Label(
            header,
            text="PDF Study Merger — Portable Generator",
            font=("Segoe UI", 14, "bold"),
            bg=surface,
            fg=warm,
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Merges PDFs in natural order (1, 2, 3...) and outputs a static PDF + interactive HTML tracker.",
            font=("Segoe UI", 9),
            bg=surface,
            fg=soft,
        ).pack(anchor="w", pady=(2, 0))

        drop_frame = tk.Frame(
            self.root,
            bg=card,
            padx=14,
            pady=12,
            highlightthickness=2,
            highlightbackground="#f59e0b",
        )
        drop_frame.pack(fill="x", padx=12, pady=6)

        drop_text = (
            "Drop PDF files anywhere in this box  —  or use the buttons below"
            if HAS_DND
            else "Use 'Select PDFs' below to add multiple PDF files (drag-and-drop optional module not loaded)"
        )
        self.drop_label = tk.Label(
            drop_frame,
            text=drop_text,
            font=("Segoe UI", 10, "bold"),
            bg=card,
            fg=warm,
        )
        self.drop_label.pack(pady=(0, 8))

        btn_row = tk.Frame(drop_frame, bg=card)
        btn_row.pack()

        tk.Button(
            btn_row,
            text="+ Select PDFs",
            command=self.pick_files,
            bg="#f59e0b",
            fg="#091a13",
            activebackground="#fbbf24",
            activeforeground="#091a13",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            btn_row,
            text="Move Up",
            command=self.move_up,
            bg=surface,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            btn_row,
            text="Move Down",
            command=self.move_down,
            bg=surface,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            btn_row,
            text="Remove Selected",
            command=self.remove_selected,
            bg=surface,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            btn_row,
            text="Clear All",
            command=self.clear_all,
            bg=surface,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side="left")

        list_frame = tk.Frame(self.root, bg=bg, padx=12, pady=4)
        list_frame.pack(fill="both", expand=True)

        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")

        self.listbox = tk.Listbox(
            list_frame,
            selectmode=tk.EXTENDED,
            bg=surface,
            fg=soft,
            selectbackground="#f59e0b",
            selectforeground="#091a13",
            font=("Consolas", 9),
            highlightthickness=1,
            highlightbackground=border,
            yscrollcommand=scrollbar.set,
        )
        self.listbox.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self.listbox.yview)

        if HAS_DND and DND_FILES:
            for widget in (self.root, drop_frame, self.drop_label, self.listbox):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self.on_drop)

        opts = tk.Frame(self.root, bg=surface, padx=14, pady=10, highlightthickness=1, highlightbackground=border)
        opts.pack(fill="x", padx=12, pady=6)

        row1 = tk.Frame(opts, bg=surface)
        row1.pack(fill="x", pady=(0, 6))

        tk.Label(row1, text="Output Folder:", font=("Segoe UI", 9, "bold"), bg=surface, fg=warm).pack(side="left")
        tk.Entry(
            row1,
            textvariable=self.output_dir_var,
            bg=card,
            fg=soft,
            insertbackground=warm,
            relief="flat",
            font=("Segoe UI", 9),
        ).pack(side="left", fill="x", expand=True, padx=8, ipady=3)

        tk.Button(
            row1,
            text="Browse...",
            command=self.pick_output_dir,
            bg=card,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=10,
            pady=3,
            cursor="hand2",
        ).pack(side="left")

        row2 = tk.Frame(opts, bg=surface)
        row2.pack(fill="x")

        tk.Label(row2, text="Study Days:", font=("Segoe UI", 9, "bold"), bg=surface, fg=warm).pack(side="left")
        tk.Spinbox(
            row2,
            from_=1,
            to=90,
            textvariable=self.days_var,
            width=5,
            bg=card,
            fg=warm,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(6, 18))

        self.cancel_btn = tk.Button(
            row2,
            text="Cancel",
            command=self.cancel_generation,
            bg=card,
            fg=warm,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            pady=6,
            state="disabled",
            cursor="hand2",
        )
        self.cancel_btn.pack(side="right", padx=(8, 0))

        self.generate_btn = tk.Button(
            row2,
            text="Generate Static PDF + Interactive HTML",
            command=self.generate_outputs,
            bg="#f59e0b",
            fg="#091a13",
            activebackground="#fbbf24",
            activeforeground="#091a13",
            font=("Segoe UI", 10, "bold"),
            relief="flat",
            padx=16,
            pady=6,
            cursor="hand2",
        )
        self.generate_btn.pack(side="right")

        status_bar = tk.Label(
            self.root,
            textvariable=self.status_var,
            anchor="w",
            bg=bg,
            fg=soft,
            font=("Segoe UI", 9),
            padx=14,
            pady=6,
        )
        status_bar.pack(fill="x")

    def _parse_dnd_paths(self, data: str) -> list[str]:
        return [p.strip("{}") for p in self.root.tk.splitlist(data) if p.strip("{}")]

    def on_drop(self, event):
        paths = self._parse_dnd_paths(event.data)
        self.add_files(paths)

    def pick_files(self):
        files = filedialog.askopenfilenames(
            title="Select PDF files to merge",
            filetypes=[("PDF Files", "*.pdf"), ("All Files", "*.*")],
        )
        if files:
            self.add_files(list(files))

    def pick_output_dir(self):
        folder = filedialog.askdirectory(title="Select output folder")
        if folder:
            self.output_dir_var.set(folder)

    def add_files(self, paths: list[str]):
        added = 0
        for p in paths:
            norm = os.path.abspath(p)
            if os.path.isdir(norm):
                for entry in os.listdir(norm):
                    full = os.path.join(norm, entry)
                    if full.lower().endswith(".pdf") and os.path.isfile(full) and full not in self.selected_files:
                        self.selected_files.append(full)
                        added += 1
            elif norm.lower().endswith(".pdf") and os.path.isfile(norm) and norm not in self.selected_files:
                self.selected_files.append(norm)
                added += 1

        self.selected_files.sort(key=lambda p: natural_sort_key(os.path.basename(p)))
        if not self.output_dir_var.get().strip() and self.selected_files:
            self.output_dir_var.set(os.path.dirname(self.selected_files[0]))

        self._refresh_listbox()
        self.status_var.set(f"Added {added} PDF(s). Total selected: {len(self.selected_files)}")

    def _refresh_listbox(self):
        self.listbox.delete(0, tk.END)
        for idx, p in enumerate(self.selected_files, start=1):
            self.listbox.insert(tk.END, f"{idx:2d}. {os.path.basename(p)}   [{os.path.dirname(p)}]")

    def move_up(self):
        sel = list(self.listbox.curselection())
        if not sel or sel[0] == 0:
            return
        for i in sel:
            self.selected_files[i - 1], self.selected_files[i] = self.selected_files[i], self.selected_files[i - 1]
        self._refresh_listbox()
        for i in sel:
            self.listbox.select_set(i - 1)

    def move_down(self):
        sel = list(self.listbox.curselection())
        if not sel or sel[-1] >= len(self.selected_files) - 1:
            return
        for i in reversed(sel):
            self.selected_files[i + 1], self.selected_files[i] = self.selected_files[i], self.selected_files[i + 1]
        self._refresh_listbox()
        for i in sel:
            self.listbox.select_set(i + 1)

    def remove_selected(self):
        sel = sorted(self.listbox.curselection(), reverse=True)
        for i in sel:
            del self.selected_files[i]
        self._refresh_listbox()
        self.status_var.set(f"Total selected: {len(self.selected_files)}")

    def clear_all(self):
        self.selected_files.clear()
        self._refresh_listbox()
        self.status_var.set("Cleared file list.")

    def post_status(self, msg: str):
        self.root.after(0, lambda: self.status_var.set(msg))

    def cancel_generation(self):
        self._cancel_event.set()
        self.cancel_btn.config(state="disabled")
        self.status_var.set("Cancelling...")

    def generate_outputs(self):
        if self._worker_thread and self._worker_thread.is_alive():
            return

        if not self.selected_files:
            messagebox.showwarning("No PDFs Selected", "Please drag or select at least one PDF file first.")
            return

        try:
            days = int(self.days_var.get().strip())
            if days < 1:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Invalid Study Days", "Please enter a valid number of study days (1 or more).")
            return

        files_snapshot = list(self.selected_files)
        out_dir = self.output_dir_var.get().strip() or os.path.dirname(files_snapshot[0])
        self._cancel_event.clear()
        self.generate_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")

        def worker():
            try:
                pdf_out, html_out, count, skipped = run_merge_pipeline(
                    files_snapshot,
                    out_dir,
                    study_days=days,
                    progress_cb=self.post_status,
                    cancel_event=self._cancel_event,
                )
                self.root.after(0, lambda: self._on_success(pdf_out, html_out, count, skipped))
            except CancelledError:
                self.root.after(0, self._on_cancelled)
            except Exception as exc:
                self.root.after(0, lambda err=exc: self._on_error(err))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _on_success(self, pdf_out: str, html_out: str, count: int, skipped: list[str]):
        self.generate_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        self.status_var.set(f"Done! Created {os.path.basename(pdf_out)} & {os.path.basename(html_out)}")

        extra = ""
        if skipped:
            extra = "\n\nSkipped unreadable/empty PDFs:\n• " + "\n• ".join(skipped[:8])

        messagebox.showinfo(
            "Success",
            f"Merged {count} PDFs into:\n\n"
            f"• Static PDF: {pdf_out}\n"
            f"• Interactive HTML: {html_out}{extra}",
        )

    def _on_cancelled(self):
        self.generate_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        self.status_var.set("Generation cancelled.")

    def _on_error(self, exc: Exception):
        self.generate_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        self.status_var.set("Error occurred.")
        messagebox.showerror("Error", f"Failed to generate files:\n{exc}")


def main():
    if HAS_DND and TkinterDnD is not None:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()
    MergerGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
