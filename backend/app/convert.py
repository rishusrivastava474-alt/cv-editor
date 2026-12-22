"""Input/output format support.

Input  : PDF, images (JPG/PNG/WEBP/BMP/TIFF/GIF - several photos = several pages),
         Word (DOCX, DOC, also ODT/RTF through LibreOffice).
Output : PDF (primary), Word (editable), PNG/JPG images.

Everything is normalised to a PDF first, so the privacy pipeline in
processor.py stays identical for every kind of upload.
"""
from __future__ import annotations

import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

import pymupdf

from .processor import WATERMARK, DetectionError, page_needs_ocr

logger = logging.getLogger("cv-privacy")

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
WORD_EXTS = {".docx", ".doc", ".odt", ".rtf"}
ALLOWED_EXTS = {".pdf"} | IMAGE_EXTS | WORD_EXTS
MAX_IMAGE_SIDE = 3200       # px; bigger phone photos are scaled down (OCR does not need more)
OFFICE_TIMEOUT_S = 120


# --------------------------------------------------------------------------- detection
def ext_of(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def detect_kind(filename: str, data: bytes) -> str:
    """Return 'pdf' | 'image' | 'word' by content (magic bytes), falling back to the extension."""
    head = data[:16]
    if data[:1024].lstrip().startswith(b"%PDF"):
        return "pdf"
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"BM")) or head[:4] in (b"II*\x00", b"MM\x00*") \
            or (head[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "image"
    if head.startswith(b"PK"):
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
            if any(n.startswith("word/") for n in names):
                return "word"
            if "mimetype" in names:
                return "word"  # ODT
        except Exception:
            pass
    if head.startswith(b"\xd0\xcf\x11\xe0") or data[:5] == b"{\\rtf":
        return "word"
    ext = ext_of(filename)
    if ext in IMAGE_EXTS:
        return "image"
    if ext in WORD_EXTS:
        return "word"
    return "unknown"


def soffice_path() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def office_available() -> bool:
    return soffice_path() is not None


def docx_export_available() -> bool:
    # find_spec instead of "import": importing pdf2docx pulls in OpenCV & co. (slow, RAM-hungry) and /api/health is
    # the first thing the host calls after start-up.
    import importlib.util
    return importlib.util.find_spec("pdf2docx") is not None


# --------------------------------------------------------------------------- inputs -> PDF
def images_to_pdf(images: list[bytes]) -> bytes:
    """One page per image, page size follows the image aspect ratio (A4 width)."""
    from PIL import Image, ImageOps

    if not images:
        raise DetectionError("EMPTY_FILE", "No image was uploaded.")
    doc = fitz.open()
    for raw in images:
        try:
            img = Image.open(io.BytesIO(raw))
            img = ImageOps.exif_transpose(img)           # phone photos: honour rotation
            if getattr(img, "n_frames", 1) > 1:
                img.seek(0)
            if img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                img = bg
            else:
                img = img.convert("RGB")
        except Exception:
            raise DetectionError("BAD_IMAGE", "One of the images could not be opened. Please upload a clear JPG or PNG.")
        w, h = img.size
        scale = min(1.0, MAX_IMAGE_SIDE / max(w, h))
        if scale < 1.0:
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
            w, h = img.size
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90, optimize=True)
        page_w = 595.0
        page = doc.new_page(width=page_w, height=page_w * h / w)
        page.insert_image(page.rect, stream=buf.getvalue())
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out


def word_to_pdf(data: bytes, filename: str) -> bytes:
    exe = soffice_path()
    if exe is None:
        raise DetectionError(
            "OFFICE_UNAVAILABLE",
            "Word files cannot be converted on this server yet (LibreOffice is not installed). "
            "Please upload the CV as PDF or image instead.",
        )
    ext = ext_of(filename) if ext_of(filename) in WORD_EXTS else ".docx"
    with tempfile.TemporaryDirectory(prefix="cvword_") as tmp:
        src = os.path.join(tmp, "cv" + ext)
        with open(src, "wb") as fh:
            fh.write(data)
        profile = os.path.join(tmp, "profile")
        cmd = [
            exe, f"-env:UserInstallation=file://{profile}", "--headless", "--norestore",
            "--nolockcheck", "--convert-to", "pdf:writer_pdf_Export", "--outdir", tmp, src,
        ]
        try:
            subprocess.run(cmd, check=True, timeout=OFFICE_TIMEOUT_S, capture_output=True,
                           env={**os.environ, "HOME": tmp})
        except subprocess.TimeoutExpired:
            raise DetectionError("WORD_TIMEOUT", "The Word file took too long to convert. Please upload it as PDF.")
        except subprocess.CalledProcessError as exc:
            logger.warning("soffice failed: %s", (exc.stderr or b"")[:300])
            raise DetectionError("WORD_CONVERT_FAILED", "This Word file could not be converted. Please save it as PDF and upload again.")
        out = os.path.join(tmp, "cv.pdf")
        if not os.path.exists(out):
            raise DetectionError("WORD_CONVERT_FAILED", "This Word file could not be converted. Please save it as PDF and upload again.")
        with open(out, "rb") as fh:
            return fh.read()


# --------------------------------------------------------------------------- PDF -> outputs
def _page_has_text(page: fitz.Page) -> bool:
    """True for pages with a real text layer (typed CVs), False for scans/pictures."""
    return not page_needs_ocr(page)


def pdf_to_images(pdf_bytes: bytes, fmt: str = "png", dpi: int = 170, base: str = "CV",
                  single: bool = False) -> tuple[bytes, str, str]:
    """Return (bytes, filename, mime).

    single=False: one page -> one image, several pages -> ZIP of images.
    single=True : all pages stitched top-to-bottom into ONE long image (easy to share on WhatsApp / e-mail)."""
    fmt = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    mime = "image/jpeg" if fmt == "jpg" else "image/png"
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if single and doc.page_count > 1:
            from PIL import Image

            sdpi = min(dpi, 130)                      # keeps the long image a sane size (7 pages ~ 11000 px)
            tiles = []
            for page in doc:
                pix = page.get_pixmap(dpi=sdpi, colorspace=fitz.csRGB, alpha=False)
                tiles.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
                del pix
            width = max(t.width for t in tiles)
            canvas = Image.new("RGB", (width, sum(t.height for t in tiles)), (255, 255, 255))
            y = 0
            for t in tiles:
                canvas.paste(t, ((width - t.width) // 2, y))
                y += t.height
            buf = io.BytesIO()
            if fmt == "jpg":
                canvas.save(buf, "JPEG", quality=88, optimize=True)
            else:
                canvas.save(buf, "PNG", optimize=False)
            return buf.getvalue(), f"{base}.{fmt}", mime
        files = []
        for i, page in enumerate(doc, start=1):
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
            files.append((f"{base}_page{i}.{fmt}", pix.tobytes("jpeg" if fmt == "jpg" else "png")))
        if len(files) == 1:
            return files[0][1], f"{base}.{fmt}", mime
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for name, content in files:
                z.writestr(name, content)
        return buf.getvalue(), f"{base}_images.zip", "application/zip"
    finally:
        doc.close()


def _images_docx(pdf_bytes: bytes) -> bytes:
    """Fallback Word file: each page as a full-width picture (not editable text)."""
    from docx import Document
    from docx.shared import Mm

    src = fitz.open(stream=pdf_bytes, filetype="pdf")
    d = Document()
    sec = d.sections[0]
    sec.left_margin = sec.right_margin = sec.top_margin = sec.bottom_margin = Mm(8)
    for i, page in enumerate(src):
        pix = page.get_pixmap(dpi=150, colorspace=fitz.csRGB, alpha=False)
        d.add_picture(io.BytesIO(pix.tobytes("png")), width=Mm(194))
        if i < src.page_count - 1:
            d.add_page_break()
    src.close()
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_PHONE = re.compile(r"(?<!\d)(?:(?:\+|00)\d{1,3}[\s-]?|91[\s-]?|0)?[6-9](?:[\s-]?\d){9}(?!\d)")
_WT = re.compile(r"(<w:t(?:\s[^>]*)?>)([^<]*)(</w:t>)")


def _watermark_run(text: str, n: int):
    """A real Word watermark (diagonal, behind the text, on every page) - the same object Word's own
    Design > Watermark button inserts."""
    from xml.sax.saxutils import quoteattr

    from docx.oxml import parse_xml

    xml = (
        f'<w:r xmlns:w="{_W_NS}" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">'
        '<w:rPr><w:noProof/></w:rPr><w:pict>'
        '<v:shapetype id="_x0000_t136" coordsize="21600,21600" o:spt="136" adj="10800" path="m@7,l@8,m@5,21600l@6,21600e">'
        '<v:formulas><v:f eqn="sum #0 0 10800"/><v:f eqn="prod #0 2 1"/><v:f eqn="sum 21600 0 @1"/><v:f eqn="sum 0 0 @2"/>'
        '<v:f eqn="sum 21600 0 @3"/><v:f eqn="if @0 @3 0"/><v:f eqn="if @0 21600 @1"/><v:f eqn="if @0 0 @2"/>'
        '<v:f eqn="if @0 @4 21600"/><v:f eqn="mid @5 @6"/><v:f eqn="mid @8 @5"/><v:f eqn="mid @7 @8"/>'
        '<v:f eqn="mid @6 @7"/><v:f eqn="sum @6 0 @5"/></v:formulas>'
        '<v:path textpathok="t" o:connecttype="custom" o:connectlocs="@9,0;@10,10800;@11,21600;@12,10800" '
        'o:connectangles="270,180,90,0"/><v:textpath on="t" fitshape="t"/>'
        '<v:handles><v:h position="#0,bottomRight" xrange="6629,14971"/></v:handles>'
        '<o:lock v:ext="edit" text="t" shapetype="t"/></v:shapetype>'
        f'<v:shape id="PowerPlusWaterMarkObject{n}" o:spid="_x0000_s{2049 + n}" type="#_x0000_t136" '
        'style="position:absolute;margin-left:0;margin-top:0;width:440pt;height:55pt;rotation:315;z-index:-251658752;'
        'mso-position-horizontal:center;mso-position-horizontal-relative:margin;'
        'mso-position-vertical:center;mso-position-vertical-relative:margin" '
        'o:allowincell="f" fillcolor="#c4c4c4" stroked="f"><v:fill opacity=".45"/>'
        f'<v:textpath style="font-family:&quot;Calibri&quot;;font-size:1pt" string={quoteattr(text)}/></v:shape>'
        '</w:pict></w:r>'
    )
    return parse_xml(xml)


LOGO_PATH = os.path.join(os.path.dirname(__file__), "assets", "logo_watermark.png")
LOGO_SIZE = (480, 482)                                   # pixel size of assets/logo_watermark.png


def _logo_run(header, n: int):
    """The agency logo as a Word picture watermark: centred, behind the text, on every page."""
    from docx.oxml import parse_xml

    rid, _ = header.part.get_or_add_image(LOGO_PATH)
    xml = (
        f'<w:r xmlns:w="{_W_NS}" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<w:rPr><w:noProof/></w:rPr><w:pict>'
        '<v:shapetype id="_x0000_t75" coordsize="21600,21600" o:spt="75" o:preferrelative="t" '
        'path="m@4@5l@4@11@9@11@9@5xe" filled="f" stroked="f"><v:stroke joinstyle="miter"/>'
        '<v:formulas><v:f eqn="if lineDrawn pixelLineWidth 0"/><v:f eqn="sum @0 1 0"/><v:f eqn="sum 0 0 @1"/>'
        '<v:f eqn="prod @2 1 2"/><v:f eqn="prod @3 21600 pixelWidth"/><v:f eqn="prod @3 21600 pixelHeight"/>'
        '<v:f eqn="sum @0 0 1"/><v:f eqn="prod @6 1 2"/><v:f eqn="prod @7 21600 pixelWidth"/>'
        '<v:f eqn="sum @8 21600 0"/><v:f eqn="prod @7 21600 pixelHeight"/><v:f eqn="sum @10 21600 0"/></v:formulas>'
        '<v:path o:extrusionok="f" gradientshapeok="t" o:connecttype="rect"/>'
        '<o:lock v:ext="edit" aspectratio="t"/></v:shapetype>'
        f'<v:shape id="LogoWatermark{n}" o:spid="_x0000_s{3100 + n}" type="#_x0000_t75" '
        'style="position:absolute;margin-left:0;margin-top:0;width:230pt;height:231pt;z-index:-251657216;'
        'mso-position-horizontal:center;mso-position-horizontal-relative:margin;'
        'mso-position-vertical:center;mso-position-vertical-relative:margin" o:allowincell="f">'
        f'<v:imagedata r:id="{rid}" o:title="logo"/></v:shape></w:pict></w:r>'
    )
    return parse_xml(xml)


def _strip_logo(pdf_bytes: bytes) -> bytes:
    """The logo is part of the PDF pages; for the editable Word file it is re-added as a real Word watermark, so
    the copy handed to pdf2docx must not contain it (otherwise it would appear twice, inside the text flow)."""
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            changed = False
            for page in doc:
                for img in page.get_images(full=True):
                    if (img[2], img[3]) == LOGO_SIZE:
                        page.delete_image(img[0])
                        changed = True
            return doc.tobytes(garbage=3, deflate=True) if changed else pdf_bytes
        finally:
            doc.close()
    except Exception as exc:
        logger.warning("could not strip logo before Word conversion: %s", exc)
        return pdf_bytes


def _scrub_docx_contacts(docx_bytes: bytes) -> tuple[bytes, int]:
    """Safety net: no e-mail address or phone number may survive anywhere in the Word file
    (body, tables, text boxes, headers, footers, footnotes)."""
    count = 0
    agency = re.sub(r"\D", "", WATERMARK)[-10:]
    src = zipfile.ZipFile(io.BytesIO(docx_bytes))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.startswith("word/") and item.filename.endswith(".xml"):
                text = data.decode("utf-8", "ignore")

                def fix(m):
                    nonlocal count
                    body = m.group(2)
                    new, n1 = _EMAIL.subn("", body)
                    kept = 0

                    def phone(pm):
                        nonlocal kept
                        if agency and re.sub(r"\D", "", pm.group(0))[-10:] == agency:
                            kept += 1                    # the agency's own number is part of the watermark line
                            return pm.group(0)
                        return ""

                    new = _PHONE.sub(phone, new)
                    n2 = len(_PHONE.findall(body)) - kept
                    count += n1 + n2
                    return m.group(1) + new + m.group(3)

                text = _WT.sub(fix, text)
                data = text.encode("utf-8")
            dst.writestr(item, data)
    return out.getvalue(), count


def _stamp_docx(docx_bytes: bytes, cv_code: str, baked: bool = False, logo: bool = True) -> bytes:
    """PDF->Word loses the diagonal watermark and the CV Code line, so both are put back as real Word objects:
    a diagonal watermark behind the text on every page, "CV Code" in every header and the agency line in
    every footer. The file's author/title properties are cleared and any e-mail / phone number is scrubbed."""
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Pt, RGBColor

        d = Document(io.BytesIO(docx_bytes))
        n = 0
        if not baked:
            # pdf2docx turns the stamped "CV Code" line / watermark text into ordinary paragraphs; they would be
            # duplicated by the real header + watermark added below.
            for para in list(d.paragraphs):
                t = para.text.strip()
                if t.startswith("CV Code:") or t == WATERMARK or (len(t) >= 8 and t in WATERMARK):
                    para._p.getparent().remove(para._p)
        for sec in d.sections:
            if baked:
                break                                     # page pictures already carry code + watermark
            heads = [sec.header]
            if sec.different_first_page_header_footer:
                heads.append(sec.first_page_header)
            foots = [sec.footer]
            if sec.different_first_page_header_footer:
                foots.append(sec.first_page_footer)
            for hdr in heads:
                hdr.is_linked_to_previous = False
                para = hdr.paragraphs[0] if hdr.paragraphs else hdr.add_paragraph()
                for r in list(para.runs):
                    r._r.getparent().remove(r._r)
                if cv_code:
                    run = para.add_run(f"CV Code: {cv_code}")
                    run.bold = True
                    run.font.size = Pt(10)
                    run.font.color.rgb = RGBColor(0x38, 0x38, 0x38)
                    para.alignment = WD_ALIGN_PARAGRAPH.LEFT
                n += 1
                para._p.append(_watermark_run(WATERMARK, n))
                if logo and os.path.exists(LOGO_PATH):
                    try:
                        para._p.append(_logo_run(hdr, n))
                    except Exception as exc:
                        logger.warning("Word logo watermark failed: %s", exc)
            for ftr in foots:
                ftr.is_linked_to_previous = False
                para = ftr.paragraphs[0] if ftr.paragraphs else ftr.add_paragraph()
                para.text = ""
                run = para.add_run((f"CV Code: {cv_code}   |   " if cv_code else "") + WATERMARK)
                run.font.size = Pt(8)
                run.font.color.rgb = RGBColor(0x70, 0x70, 0x70)
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cp = d.core_properties
        cp.author = cp.last_modified_by = cp.title = cp.subject = cp.comments = cp.keywords = ""
        out = io.BytesIO()
        d.save(out)
        stamped = out.getvalue()
    except Exception as exc:
        logger.warning("Could not stamp docx: %s", exc)
        stamped = docx_bytes
    try:
        cleaned, found = _scrub_docx_contacts(stamped)
        if found:
            logger.warning("Word export: removed %s leftover e-mail/phone value(s)", found)
        return cleaned
    except Exception as exc:
        logger.warning("docx contact scrub failed: %s", exc)
        return stamped


def pdf_to_docx(pdf_bytes: bytes, cv_code: str = "", logo: bool = True) -> tuple[bytes, bool]:
    """Return (docx_bytes, editable). Text CVs become an editable Word document;
    scanned/image CVs (no text to edit) fall back to pictures of the pages."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        editable = any(_page_has_text(p) for p in doc)
    finally:
        doc.close()
    if editable and docx_export_available():
        try:
            from pdf2docx import Converter

            with tempfile.TemporaryDirectory(prefix="cvdocx_") as tmp:
                src = os.path.join(tmp, "in.pdf")
                dst = os.path.join(tmp, "out.docx")
                with open(src, "wb") as fh:
                    fh.write(_strip_logo(pdf_bytes))
                cv = Converter(src)
                try:
                    cv.convert(dst, start=0, end=None)
                finally:
                    cv.close()
                with open(dst, "rb") as fh:
                    return _stamp_docx(fh.read(), cv_code, logo=logo), True
        except Exception as exc:
            logger.warning("pdf2docx failed, using picture fallback: %s", exc)
    return _stamp_docx(_images_docx(pdf_bytes), cv_code, baked=True), False
