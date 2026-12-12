"""Regression tests for the 4 real-world CVs that failed:

* Dr. Poonam Bhasne     - "DMC/R/02384", glued name "PoonamBhasne", two mobile numbers, header address block
* Dr. Lakshmi Sankhyan  - "Delhi Medical Council (DMC)- 85778"
* Dr. Sanjay Rathore    - table row "Medical Council Registration | MP 29443"
* Dr. Deepak Dhakad     - "Dr. Name, MBBS, MD (General Medicine)" header, e-mail digits inside the phone line,
                          date of birth repeated in the declaration
"""
import pytest

from app import processor as P


def reg_hits(text: str) -> str:
    return " || ".join(sorted({m.group(0) for pat in P.REG_EXTRA_RES for m in pat.finditer(text)}, key=len))


@pytest.mark.parametrize("line, must_hide", [
    ("Delhi Medical Council (DMC/R/02384): registered since January 2005", "DMC/R/02384"),
    ("• Delhi Medical Council (DMC)- 85778", "85778"),
    ("DMC Reg. No. 12345", "12345"),
    ("DMC-85778", "85778"),
    ("DMC 85778", "85778"),
    ("Registered with Karnataka Medical Council, KMC 54321", "54321"),
    ("Maharashtra Medical Council Regd. No. 2009/04/1234", "2009/04/1234"),
    ("MMC 2012/05/1234", "2012/05/1234"),
    ("NMC UID 12345", "12345"),
    ("HN/26086", "26086"),
])
def test_council_numbers_are_matched_in_every_style(line, must_hide):
    assert must_hide in reg_hits(line), line


@pytest.mark.parametrize("line", [
    "CMC Vellore 2012",                   # college + year is not a registration number
    "CMC 2012-2015",
    "State Council of Educational Research",
])
def test_college_and_year_text_is_not_treated_as_registration(line):
    assert reg_hits(line) == "", line


def test_names_drop_credentials_and_glued_words():
    assert P.clean_name_text("Dr. Deepak Dhakad, MBBS, MD (General Medicine)") == "Dr. Deepak Dhakad"
    assert P.clean_name_text("Dr. Sudesh Kumar MBBS MS MCh") == "Dr. Sudesh Kumar"
    assert P.clean_name_text("Dr PoonamBhasne") == "DR. Poonam Bhasne"
    assert P.clean_name_text("Dr. John McDonald") == "Dr. John McDonald"          # real CamelCase surname is kept
    assert P.looks_like_name(P.clean_name_text("Dr. Deepak Dhakad, MBBS, MD (General Medicine)"))


def test_phone_uses_first_valid_number_and_ignores_email_digits():
    assert P.normalize_phone("# 91-9911264844, 8800116012") == "9911264844"
    assert P.normalize_phone("9461626702 | Email: dhakadeepak98@gmail.com | Delhi") == "9461626702"
    assert P.normalize_phone("+91-8586045811") == "8586045811"
    assert P.normalize_phone("0091 9811122233 / 9999988888") == "9811122233"
    assert P.generate_cv_code("Dr Poonam Bhasne", "# 91-9911264844, 8800116012") == "DR. PB 4844"
    assert P.generate_cv_code("Dr. Deepak Dhakad", "9461626702 | Email: dhakadeepak98@gmail.com") == "DR. DD 6702"


# ---------------------------------------------------------------- full PDF round-trips
fitz = pytest.importorskip("fitz")


def _pdf(lines_by_page, cols=None):
    doc = fitz.open()
    for lines in lines_by_page:
        page = doc.new_page()
        y = 60
        for item in lines:
            if isinstance(item, tuple):               # (x, text) for a second table column
                x, text = item
                page.insert_text((x, y - 18), text, fontsize=11)
                continue
            page.insert_text((45, y), item, fontsize=11)
            y += 18
    return doc.tobytes()


def _text(result):
    doc = fitz.open(stream=result.pdf_bytes, filetype="pdf")
    try:
        return "\n".join(p.get_text() for p in doc)
    finally:
        doc.close()


def test_dmc_in_parentheses_is_removed_everywhere():
    pdf = _pdf([[
        "Dr. Anita Verma, MBBS, MD (General Medicine)",
        "Phone: 9461626702 | Email: anita.verma98@gmail.com | Delhi",
        "SUMMARY", "Physician with 5 years of experience.",
        "MEMBERSHIPS & REGISTRATIONS",
        "Delhi Medical Council (DMC/R/02384): registered since January 2005",
        "Registration:",
        "  Delhi Medical Council (DMC)- 85778",
        "PERSONAL DETAILS",
        "Date of Birth: 27 March 1998",
        "DECLARATION",
        "Date: 27 March 1998",
    ]])
    result = process_pdf(pdf, "cv.pdf")
    text = _text(result)
    assert result.cv_code == "DR. AV 6702"
    for secret in ("02384", "85778", "DMC/R", "27 March 1998", "9461626702", "anita.verma98"):
        assert secret not in text, secret
    assert "Physician with 5 years of experience" in text


def test_table_row_registration_value_is_removed():
    pdf = _pdf([[
        "DR. SANJAY RATHORE",
        "Mobile: +91-8959087067 | Email: srr@gmail.com",
        "REGISTRATION & PERSONAL DETAILS",
        "Medical Council Registration",
        (300, "MP 29443"),
        "Languages Known: Hindi and English",
    ]])
    result = process_pdf(pdf, "cv.pdf")
    text = _text(result)
    assert "29443" not in text
    assert "Hindi and English" in text


def test_header_address_block_with_pin_code_is_removed():
    pdf = _pdf([[
        "Dr Poonam Bhasne                         Mobile # 91-9911264844, 8800116012",
        "MBBS, DNB                                Email id# pbhasne@gmail.com",
        "210, S.F.S. Flats,",
        "Rajouri Apartments,",
        "Rajouri garden,",
        "New Delhi 110064",
        "QUALIFICATION", "MBBS 1999-2003 Maulana Azad Medical College",
    ]])
    result = process_pdf(pdf, "cv.pdf")
    text = _text(result)
    assert result.cv_code == "DR. PB 4844"
    for secret in ("110064", "Rajouri", "S.F.S", "9911264844", "8800116012", "pbhasne"):
        assert secret not in text, secret
    assert "Maulana Azad Medical College" in text


def test_line_leaks_predicate():
    nc = "poonambhasne"
    assert "registration" in P.line_leaks("Delhi Medical Council (DMC/R/02384)", nc, "9911264844")
    assert "mobile" in P.line_leaks("Call 99112 64844", nc, "9911264844")
    assert "email" in P.line_leaks("pbhasne@gmail.com", nc, "9911264844")
    assert "name" in P.line_leaks("Dr Poonam Bhasne", nc, "9911264844")
    assert P.line_leaks("Maulana Azad Medical College 1999-2003", nc, "9911264844") == []
    assert P.line_leaks("Consultant Dermatologist 2019 to present", nc, "9911264844") == []


def test_invisible_characters_do_not_break_names():
    """Google Docs exports put U+200B between words: "Dr PoonamBhasne​"."""
    assert P.clean_text("Dr​ PoonamBhasne​") == "Dr PoonamBhasne"
    words = [(0, 0, 10, 10, "Dr​", 0, 0, 0), (12, 0, 20, 10, "​", 0, 0, 1), (22, 0, 60, 10, "PoonamBhasne​", 0, 0, 2)]
    assert [w[4] for w in P.clean_words_list(words)] == ["Dr", "PoonamBhasne"]
    assert P.clean_name_text(P.clean_text("Dr PoonamBhasne​")) == "DR. Poonam Bhasne"


def _line(words, y=100.0):
    ws = [(x, y, x + 50, y + h, t, 0, 0, i) for i, (t, x, h) in enumerate(words)]
    return {"text": " ".join(w[4] for w in ws),
            "rect": __import__("fitz").Rect(min(w[0] for w in ws), y, max(w[2] for w in ws), y + max(w[3] - w[1] for w in ws)),
            "words": ws}


def test_prominent_name_found_even_when_glued_to_other_text():
    body = [_line([("Surgical", 20, 9), ("Gastroenterologist", 80, 9), ("with", 200, 9), ("experience", 240, 9)], y=400)]
    glued = _line([("MAHESH", 200, 18), ("TIWARI", 260, 18), ("©", 320, 9), ("SURGICAL", 340, 9), ("GASTROENTEROLOGIST", 400, 9)], y=90)
    got = P.prominent_name_windows([glued] + body, 842)
    assert got and got[0]["text"] == "MAHESH TIWARI"
    assert P.prominent_name_windows(body, 842) == []          # nothing prominent -> no guess


def test_merged_ocr_textpage_adds_missed_words_without_duplicates():
    class TP:
        def __init__(self, words): self.w = words
        def extractWORDS(self): return list(self.w)

    a = TP([(10, 10, 60, 20, "Chitaipur", 0, 0, 0)])
    b = TP([(10, 10, 61, 20, "Chitaipur", 0, 0, 0),                     # same word seen again -> not duplicated
            (10, 100, 90, 120, "MAHESH", 0, 1, 0), (95, 100, 160, 120, "TIWARI", 0, 1, 1)])   # only the 2nd pass read it
    m = P._MergedTextPage([a, b])
    assert [w[4] for w in m.extractWORDS()].count("Chitaipur") == 1
    assert {"MAHESH", "TIWARI"} <= {w[4] for w in m.extractWORDS()}
    assert m.search("Mahesh Tiwari")                                      # searchable across words, any case


def test_remove_photo_option_is_wired():
    import inspect
    assert "remove_photo" in inspect.signature(P.process_pdf).parameters
    assert inspect.signature(P.process_pdf).parameters["remove_photo"].default is True


def test_address_words_are_never_a_name():
    for t in ("Rajouri Apartments", "OppositeShadley School", "Roshan Lane Kumar", "Sector Singh"):
        assert not P.looks_like_name(t), t
    assert P.looks_like_name("Dr. Charu Sharma") and P.looks_like_name("Mahesh Tiwari")


def test_sidebar_label_with_value_below_is_not_glued_to_other_column():
    F = __import__("fitz")

    def ln(text, x0, y0, x1):
        return {"text": text, "rect": F.Rect(x0, y0, x1, y0 + 10), "words": []}

    label = ln("ADDRESS:", 10, 100, 60)
    below = ln("D-201, PRESIDENT", 10, 112, 90)
    other = ln("All India Institute of Medical Sciences", 210, 100, 380)
    assert P._value_is_below(label, [label, below, other])
    table_label = ln("Phone:", 10, 100, 50)
    next_label = ln("Email:", 10, 112, 50)
    assert not P._value_is_below(table_label, [table_label, next_label])      # table: value is to the right


def test_garbled_email_line_under_phone_is_removed_by_position():
    F = __import__("fitz")

    def ln(text, x0, y0, x1, nw):
        ws = [(x0 + i * 10, y0, x0 + i * 10 + 8, y0 + 10, "w", 0, 0, i) for i in range(nw)]
        return {"text": text, "rect": F.Rect(x0, y0, x1, y0 + 10), "words": ws}

    class Pg:                                   # minimal page stand-in
        number = 0
        rect = F.Rect(0, 0, 595, 842)
    lines = [ln("Marthandam, India 629158", 180, 226, 300, 3), ln("9751385315", 193, 244, 250, 1),
             ln("dalaiaatleacii aaa", 193, 260, 300, 2),                     # OCR garbage where the e-mail is
             ln("SUMMARY", 73, 314, 120, 1)]
    got = P.contact_stack_rects(Pg(), lines)
    ys = sorted({round(r.y0) for r in got})
    assert any(abs(y - 258) <= 3 for y in ys), ys                            # garbled line removed with the contact block
    assert not any(y >= 310 for y in ys)                                     # the next section is untouched


def test_photo_detector_choice_depends_on_memory(monkeypatch):
    from app import photo
    monkeypatch.delenv("PHOTO_DETECTOR", raising=False)
    monkeypatch.setattr(photo, "memory_limit_mb", lambda: 512.0)
    assert photo.mediapipe_allowed() is False                  # small instance -> light OpenCV detector
    monkeypatch.setattr(photo, "memory_limit_mb", lambda: 4096.0)
    assert photo.mediapipe_allowed() is True
    monkeypatch.setattr(photo, "memory_limit_mb", lambda: None)
    assert photo.mediapipe_allowed() is False                  # unknown -> be safe
    monkeypatch.setenv("PHOTO_DETECTOR", "mediapipe")
    assert photo.mediapipe_allowed() is True


def test_isolated_worker_survives_crash_and_timeout():
    import pytest
    from app import isolated
    assert isolated.run("app.processor", "normalize_phone", ("+91-9911264844",)) == "9911264844"
    with pytest.raises(isolated.WorkerCrashed):
        isolated.run("os", "_exit", (9,))
    with pytest.raises(isolated.WorkerTimeout):
        isolated.run("time", "sleep", (30,), timeout=1)


def test_detection_error_pickles():
    import pickle
    from app.processor import DetectionError
    e = pickle.loads(pickle.dumps(DetectionError("NAME_NOT_FOUND", "m", ["name"], {"a": 1})))
    assert (e.code, e.missing, e.hints) == ("NAME_NOT_FOUND", ["name"], {"a": 1})


def test_tsv_to_words_maps_pixels_to_page_points():
    from app.processor import tsv_to_words
    tsv = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n" \
          "5\t1\t1\t1\t1\t1\t600\t300\t300\t60\t90\tSHALIMA\n5\t1\t1\t1\t1\t2\t10\t10\t5\t5\t5\tnoise\n"
    w = tsv_to_words(tsv, 0, 0, 300 / 72)
    assert len(w) == 1 and w[0][4] == "SHALIMA" and round(w[0][0]) == 144 and round(w[0][1]) == 72


def test_institution_line_is_never_taken_as_a_name():
    from app.processor import BAD_NAME_RE, looks_like_name
    for t in ("Dr SNMC Government & Medical College Attached Hospitals", "Dr SGMCAH Government Medical College"):
        assert BAD_NAME_RE.search(t) and not looks_like_name(t)
    assert looks_like_name("DR SHALIMA S")


def test_photo_candidate_with_text_inside_is_rejected():
    from app import photo

    class R:  # minimal stand-ins: 5 words inside the candidate rectangle
        pass

    import app.photo as ph
    words = [(100 + i * 12, 100, 110 + i * 12, 110, "w", 0, 0, i) for i in range(5)]

    class Page:
        number = 0

        def get_text(self, kind):
            return words

    assert ph._text_words_in(Page(), ph.fitz.Rect(90, 90, 200, 120)) == 5
    assert ph._text_words_in(Page(), ph.fitz.Rect(300, 300, 400, 400)) == 0


def test_degree_line_is_not_a_name_and_title_plus_single_name_is():
    from app.processor import BAD_NAME_RE, generate_cv_code, looks_like_name
    assert BAD_NAME_RE.search("MBBS, MS (Obstetrics & Gynecology)") and not looks_like_name("MS Obstetrics Gynecology")
    assert generate_cv_code("DR. NIKITA", "+91-8072405922") == "DR. N 5922"


def test_highlight_and_white_strip_are_applied(monkeypatch):
    from app import highlight as H

    calls = {"annot": [], "band": [], "redact": [], "white": []}

    class Annot:
        def set_colors(self, **k): calls["annot_color"] = k
        def set_opacity(self, v): pass
        def update(self): pass

    class Page:
        rect = H.fitz.Rect(0, 0, 600, 800)

        def __init__(self, words): self._w = words
        def get_text(self, kind): return self._w
        def add_highlight_annot(self, quads): calls["annot"].append(quads); return Annot()
        def add_redact_annot(self, rect, fill=None): calls["redact"].append((rect, fill))
        def apply_redactions(self, **k): calls["applied"] = k
        def draw_rect(self, r, **k):
            (calls["white"] if k.get("fill") == (1, 1, 1) else calls["band"]).append(r)

    class Doc:
        page_count = 2
        def __init__(self): self.pages = [Page([(100, 100, 150, 112, "Education", 0, 0, 0), (160, 100, 200, 112, "MBBS", 0, 0, 1)]), Page([])]
        def __getitem__(self, i): return self.pages[i]
        def tobytes(self, **k): return b"%PDF-new"
        def close(self): pass

    monkeypatch.setattr(H.fitz, "open", lambda *a, **k: Doc())
    boxes = [{"page": 0, "rect": [0.1, 0.1, 0.5, 0.2]}, {"page": 1, "rect": [0.1, 0.1, 0.5, 0.2]},
             {"page": 7, "rect": [0, 0, 1, 1]}, {"page": 0, "rect": ["x"]}, {"page": 0, "rect": [0.2, 0.2, 0.2, 0.2]},
             {"page": 0, "rect": [0.6, 0.6, 0.9, 0.65], "kind": "cover"}]
    out, n = H.apply_highlights(b"%PDF-old", boxes, "green")
    assert (out, n) == (b"%PDF-new", 3)
    assert len(calls["annot"]) == 1 and len(calls["band"]) == 1       # words on page 1; tinted band on the empty page 2
    assert len(calls["redact"]) == 1 and calls["redact"][0][1] == (1, 1, 1) and len(calls["white"]) == 1
    assert H.COLORS["green"] == calls["annot_color"]["stroke"]


def _docx_with(text_lines, header=""):
    import io
    from docx import Document
    d = Document()
    for line in text_lines:
        d.add_paragraph(line)
    if header:
        d.sections[0].header.paragraphs[0].text = header
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_word_export_gets_real_watermark_code_and_no_contacts():
    import io
    import zipfile
    from app import convert
    raw = _docx_with(["CV Code: OLD 1111", "Contact +91-98765 43210 amit@gmail.com", "MBBS 2010-2016", "2019 2020 2021 2022"])
    out = convert._stamp_docx(raw, "DR. SC 3210")
    z = zipfile.ZipFile(io.BytesIO(out))
    xml = " ".join(z.read(n).decode() for n in z.namelist() if n.startswith("word/") and n.endswith(".xml"))
    assert "PowerPlusWaterMarkObject" in xml and "CV Code: DR. SC 3210" in xml
    assert "OLD 1111" not in xml                      # duplicate stamp from pdf2docx is dropped
    assert "amit@gmail.com" not in xml and "98765" not in xml
    assert "2010-2016" in xml and "2019 2020 2021 2022" in xml   # years are not mistaken for phone numbers
    assert "9891417909" in xml                        # the agency's own number stays in the footer


def test_picture_word_file_is_not_stamped_twice():
    import io
    import zipfile
    from app import convert
    out = convert._stamp_docx(_docx_with(["page picture"]), "DR. SC 3210", baked=True)
    xml = " ".join(zipfile.ZipFile(io.BytesIO(out)).read(n).decode() for n in ("word/document.xml",))
    assert "PowerPlusWaterMarkObject" not in xml


def test_logo_watermark_is_inserted_once_and_reused(monkeypatch):
    from app import processor as P

    import os
    assert os.path.exists(P.LOGO_WATERMARK_PATH)
    calls = []

    class Page:
        rect = P.fitz.Rect(0, 0, 595, 842)

        def insert_textbox(self, *a, **k): return 1
        def insert_text(self, *a, **k): return 1
        def insert_image(self, box, **k):
            calls.append(k)
            return 77

    class Doc(list):
        pass

    monkeypatch.setattr(P, "_band_is_busy", lambda *a, **k: True)
    if not hasattr(P.fitz.Matrix(1, 1), "prerotate"):           # the offline shim has no rotation maths
        monkeypatch.setattr(P.fitz.Matrix, "prerotate", lambda self, a: self, raising=False)
    P.add_watermark_and_code(Doc([Page(), Page(), Page()]), "DR. A 1234", "WM")
    assert "filename" in calls[0] and calls[1]["xref"] == 77 and calls[2]["xref"] == 77
    calls.clear()
    P.add_watermark_and_code(Doc([Page()]), "DR. A 1234", "WM", add_logo=False)
    assert calls == []
