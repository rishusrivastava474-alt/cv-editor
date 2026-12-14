"""Highlighting for the finished (already protected) CV.

* find_sections(): detects the section headings of a typed CV (EDUCATION, EXPERIENCE, ...) and the page area each
  section covers, so the user can highlight a whole section with one click.
* render_pages(): small page pictures for the highlight editor in the browser.
* apply_highlights(): paints the chosen areas. On pages with a text layer the real *words* inside an area get a
  highlighter mark (a proper PDF highlight annotation, so it also survives PNG/JPG export and, as far as
  pdf2docx allows, Word export). Scanned pages have no words, so a translucent colour band is used instead.

All coordinates that travel between browser and server are *fractions of the page* (0..1), so they do not
depend on the page size or the zoom of the preview.
"""
from __future__ import annotations

import base64
import logging
import re
import statistics

import fitz

logger = logging.getLogger("cv-privacy")

COLORS = {
    "yellow": (1.0, 0.90, 0.20),
    "green": (0.55, 0.88, 0.45),
    "blue": (0.50, 0.78, 1.0),
    "pink": (1.0, 0.62, 0.78),
    "orange": (1.0, 0.72, 0.30),
}
MAX_PAGES = 12
SECTION_WORDS = re.compile(
    r"education|qualification|experience|skill|publication|project|training|achievement|award|reference|objective|"
    r"summary|profile|membership|registration|research|language|interest|declaration|personal|internship|"
    r"fellowship|certification|course|responsibilit|contact|employment|work|academic|presentation|conference|"
    r"book|teaching|licen[sc]e|expertise|about|hobbies|strength|career|curriculum|additional|address|"
    r"clinical|surgical|thesis|dissertation|volunteer|extra|activities|accomplishment|position", re.I)
BULLET_RE = re.compile(r"^[\s•●▪■·‣\-*➢✓✔\U0001F449]+")


def _lines(page: fitz.Page) -> list[dict]:
    """Text lines of a page with size / bold / caps information (horizontal text only)."""
    out = []
    try:
        blocks = page.get_text("dict").get("blocks", [])
    except Exception:
        return out
    for b in blocks:
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            d = ln.get("dir", (1, 0))
            if abs(d[1]) > 0.05:                        # rotated text (diagonal watermark)
                continue
            spans = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
            if not spans:
                continue
            text = " ".join(s["text"].strip() for s in spans).strip()
            size = max(s.get("size", 0) for s in spans)
            bold = sum(len(s["text"]) for s in spans if (s.get("flags", 0) & 16) or "bold" in s.get("font", "").lower())
            total = sum(len(s["text"]) for s in spans) or 1
            out.append({"text": text, "size": size, "bold": bold / total > 0.6, "rect": fitz.Rect(ln["bbox"])})
    out.sort(key=lambda l: (round(l["rect"].y0), l["rect"].x0))
    return out


def _is_heading(line: dict, body_size: float) -> bool:
    text = BULLET_RE.sub("", line["text"]).strip()
    if text != line["text"].strip() or text.upper().startswith("CV CODE"):
        return False                                    # bullet items and the stamped CV Code are never headings
    words = text.split()
    letters = [c for c in text if c.isalpha()]
    if not (1 <= len(words) <= 9) or len(letters) < 4 or text.endswith((".", ",", ";")):
        return False
    if text[0] in "()[]-" or re.match(r"^\d+\s*[.)]", text) or text.count("(") != text.count(")"):
        return False                                    # wrapped fragment such as "(MUHS)" or "patients)"
    if re.search(r"\d{4}", text) and len(words) > 5:
        return False
    keyword = bool(SECTION_WORDS.search(text))
    upper = sum(c.isupper() for c in letters) / len(letters)
    bigger = line["bold"] and line["size"] >= body_size * 1.05
    if upper >= 0.85:
        return keyword or len(words) >= 2 or bigger
    return (keyword and (line["bold"] or line["size"] >= body_size * 1.08) and len(words) <= 7) or (bigger and len(words) <= 6)


def find_sections(pdf_bytes: bytes) -> list[dict]:
    """[{"title", "segments": [{"page", "rect": [x0, y0, x1, y1]}]}] - rect as fractions of the page."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pages = []
        for pno, page in enumerate(doc):
            if pno >= MAX_PAGES:
                break
            ls = [l for l in _lines(page) if not l["text"].upper().startswith("CV CODE")]
            pages.append((page, ls))
        sizes = [l["size"] for _, ls in pages for l in ls if len(l["text"]) > 25]
        body = statistics.median(sizes) if sizes else 10.0

        sections: list[dict] = []
        current = None                                  # section that continues across a page break
        for pno, (page, ls) in enumerate(pages):
            if not ls:
                continue
            W, H = page.rect.width, page.rect.height
            left = max(min(l["rect"].x0 for l in ls) - 6, 0)
            right = min(max(l["rect"].x1 for l in ls) + 6, W)
            marks = [i for i, l in enumerate(ls) if _is_heading(l, body)]
            bounds = [0] + marks if (not marks or marks[0] != 0) else marks
            for k, start in enumerate(bounds):
                end = bounds[k + 1] if k + 1 < len(bounds) else len(ls)
                chunk = ls[start:end]
                if not chunk:
                    continue
                is_head = start in marks
                if is_head:
                    title = BULLET_RE.sub("", chunk[0]["text"]).strip().rstrip(":").strip()
                    current = {"title": title.title() if title.isupper() else title, "segments": []}
                    sections.append(current)
                elif current is None:
                    current = {"title": "Top of the CV", "segments": []}
                    sections.append(current)
                y0 = chunk[0]["rect"].y0 - 3
                y1 = chunk[-1]["rect"].y1 + 3
                if y1 <= 0 or y1 - y0 < 10:
                    continue
                current["segments"].append({
                    "page": pno,
                    "rect": [round(left / W, 4), round(max(y0, 0) / H, 4), round(right / W, 4), round(min(y1, H) / H, 4)],
                })
        merged: list[dict] = []
        for sec in sections:
            if not sec["segments"]:
                continue
            same = next((m for m in merged if m["title"].lower() == sec["title"].lower()), None)
            if same:
                same["segments"].extend(sec["segments"])
            else:
                merged.append(sec)
        return merged
    finally:
        doc.close()


def render_pages(pdf_bytes: bytes, dpi: int = 80) -> list[dict]:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        out = []
        for pno, page in enumerate(doc):
            if pno >= MAX_PAGES:
                break
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
            out.append({"w": round(page.rect.width, 1), "h": round(page.rect.height, 1),
                        "img": "data:image/jpeg;base64," + base64.b64encode(pix.tobytes("jpeg")).decode("ascii")})
        return out
    finally:
        doc.close()


def _clean_boxes(boxes, page_count: int) -> list[tuple[int, tuple[float, float, float, float], str]]:
    """Valid boxes as (page, (x0, y0, x1, y1), kind). kind is "hl" (highlight) or "cover" (white strip)."""
    out = []
    for b in boxes or []:
        try:
            p = int(b["page"])
            x0, y0, x1, y1 = (min(max(float(v), 0.0), 1.0) for v in b["rect"])
            kind = "cover" if str(b.get("kind", "hl")).lower() in ("cover", "white", "strip") else "hl"
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        if 0 <= p < page_count and (x1 - x0) > 0.005 and (y1 - y0) > 0.003:
            out.append((p, (x0, y0, x1, y1), kind))
    return out[:300]


def _mark(page, rects: list, rgb, words: bool = True) -> str:
    """Paint `rects` on `page`. Over real words: a highlight annotation (falls back to translucent bands).
    Over pictures / scanned pages (no words): a translucent colour band."""
    if words:
        try:
            annot = page.add_highlight_annot(quads=[getattr(fitz.Rect(r), "quad", fitz.Rect(r)) for r in rects])
            try:
                annot.set_colors(stroke=rgb)
                annot.set_opacity(0.55)
            except Exception:
                pass
            annot.update()
            return "annotation"
        except Exception as exc:                        # PyMuPDF differences must never block the user
            logger.warning("highlight annotation failed (%s: %s) - using plain bands", type(exc).__name__, exc)
    for r in rects:
        try:
            page.draw_rect(fitz.Rect(r), color=None, fill=rgb, fill_opacity=0.38, overlay=True)
        except TypeError:                               # very old PyMuPDF without fill_opacity
            page.draw_rect(fitz.Rect(r), color=None, fill=(min(1, rgb[0] + .1), min(1, rgb[1] + .1), min(1, rgb[2] + .1)),
                           overlay=True)
    return "band"


def _words_in(page, area) -> list:
    """Real text words whose centre lies inside `area` (same rule the highlight uses)."""
    out = []
    try:
        for w in page.get_text("words"):
            cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
            if area.x0 <= cx <= area.x1 and area.y0 <= cy <= area.y1 and str(w[4]).strip():
                out.append(w)
    except Exception:
        return []
    return out


def _cover(page, area) -> None:
    """White strip, WORD BY WORD. Only the words whose centre is under the strip are erased (each word's own
    rectangle), so a neighbouring qualification / heading that merely touches the box stays. If the area has no
    real words (scanned page, picture) the whole box is erased instead.
    The text and picture pixels are really removed (redaction), and white is also drawn on top."""
    words = _words_in(page, area)
    if words:
        targets = []
        for w in words:
            h = w[3] - w[1]
            targets.append(fitz.Rect(w[0] - 0.5, w[1] + 0.12 * h, w[2] + 0.5, w[3] - 0.12 * h))
    else:
        targets = [area]
    try:
        for t in targets:
            page.add_redact_annot(t, fill=(1, 1, 1))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                              text=fitz.PDF_REDACT_TEXT_REMOVE)
    except Exception as exc:
        logger.warning("white strip: redaction failed (%s: %s) - painting over only", type(exc).__name__, exc)
    for t in targets:
        page.draw_rect(t, color=None, fill=(1, 1, 1), width=0, overlay=True)


def _area(page, box) -> "fitz.Rect":
    W, H = page.rect.width, page.rect.height
    x0, y0, x1, y1 = box
    return fitz.Rect(x0 * W, y0 * H, x1 * W, y1 * H)


def apply_highlights(pdf_bytes: bytes, boxes, color: str = "yellow") -> tuple[bytes, int]:
    """Return (new_pdf, number_of_areas_applied). White strips are applied first, highlights after."""
    rgb = COLORS.get((color or "").lower(), COLORS["yellow"])
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        cleaned = _clean_boxes(boxes, doc.page_count)
        done = 0
        covers: dict[int, list] = {}
        for pno, box, kind in cleaned:
            if kind == "cover":
                area = _area(doc[pno], box)
                _cover(doc[pno], area)
                covers.setdefault(pno, []).append(area)
                done += 1
        for pno, box, kind in cleaned:
            if kind != "hl":
                continue
            page = doc[pno]
            area = _area(page, box)
            lines: dict[tuple, list] = {}
            try:
                for w in page.get_text("words"):
                    cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
                    if area.x0 <= cx <= area.x1 and area.y0 <= cy <= area.y1 and str(w[4]).strip():
                        lines.setdefault((w[5], w[6]), []).append(w)
            except Exception:
                lines = {}
            if lines:
                rects = [fitz.Rect(min(w[0] for w in ws), min(w[1] for w in ws) - 1,
                                   max(w[2] for w in ws), max(w[3] for w in ws) + 1) for ws in lines.values()]
                _mark(page, rects, rgb, words=True)
            else:                                       # scanned page / picture: tinted band over the area
                inside = any((area & c).get_area() > 0.6 * max(area.get_area(), 1e-6) for c in covers.get(pno, []))
                if inside:
                    continue                            # nothing to highlight under a white strip
                _mark(page, [area], rgb, words=False)
            done += 1
        try:
            return doc.tobytes(garbage=3, deflate=True), done
        except Exception:
            return doc.tobytes(), done
    finally:
        doc.close()
