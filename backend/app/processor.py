from __future__ import annotations

import difflib
import io
import json
import logging
import os
import time
import re
import shutil
from dataclasses import dataclass, field

import fitz

from . import photo, signature

logger = logging.getLogger("cv-privacy")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

# Selectable agency watermarks (key -> text printed diagonally on every page).
WATERMARKS = {
    "space_consultant": {"label": "Space Consultant – 9891417909",
                         "text": "Space Consultant Ph.9891417909", "suffix": "Space_Consultant"},
    "first_employer": {"label": "FirstEmployer – 8882968815",
                       "text": "FirstEmployer Ph.8882968815", "suffix": "FirstEmployer"},
}
DEFAULT_WATERMARK = "space_consultant"
WATERMARK = WATERMARKS[DEFAULT_WATERMARK]["text"]      # kept for backwards compatibility


def resolve_watermark(key: str | None) -> dict:
    key = (key or DEFAULT_WATERMARK).strip().lower()
    if key not in WATERMARKS:
        raise DetectionError("BAD_WATERMARK", "Please choose a valid watermark from the list.")
    return {"key": key, **WATERMARKS[key]}

TITLE_RE = re.compile(r"^(DR|MR|MRS|MS|PROF)\.?\s*$", re.I)

# Deliberately broad phone detection. A value is accepted as a phone only
# after normalization to a plausible 10-digit Indian/international number.
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s().-]*)?(?:\d[\s().-]*){9,13}\d(?!\d)"
)
EMAIL_RE = re.compile(
    r"(?i)(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+(?![\w.-])"
)

NAME_LABEL_RE = re.compile(
    r"^\s*(?:candidate\s+name|full\s+name|name)\s*(?:[:\-–—])?\s*(.*)$", re.I
)
PHONE_LABEL_RE = re.compile(
    r"^\s*(?:mobile|phone|telephone|contact|contact\s+no|contact\s+number|"
    r"phone\s+no|phone\s+number|mobile\s+no|mobile\s+number|"
    r"m(?=\s*(?:[:\-–—])))\.?\s*(?:number|no\.?)?\s*(?:[:\-–—])?\s*(.*)$", re.I
)
PLACE_LABEL_RE = re.compile(
    r"^\s*(?:place|residence|residing\s+at)\s*(?:[:\-–—])\s*(.*)$", re.I
)
LOCATION_LABEL_RE = re.compile(
    r"^\s*(?:location|current\s+location|present\s+location|city|address\s*/\s*location)\s*(?:[:\-–—])?\s*(.*)$", re.I
)
EMAIL_LABEL_RE = re.compile(
    r"^\s*(?:e[-\s]?mail|email\s+id|email\s+i['’]?d)\s*(?:[:\-–—])?\s*(.*)$", re.I
)
ADDRESS_LABEL_RE = re.compile(
    r"^\s*(?:address(?:\s*\.?\s*(?:no|number)\s*\d*)?|address\s+for\s+(?:correspondence|communication)|"
    r"(?:permanent|current|present|residential|resident|contact|correspondence|postal|mailing|communication|"
    r"local|home|house|personal)\s+address(?:\s*\.?\s*(?:no|number)\s*\d*)?|"
    r"residence|residential\s+location)\s*(?:[:\-–—])?\s*(.*)$", re.I
)
DOB_LABEL_RE = re.compile(
    r"^\s*(?:date\s+of\s+birth|dob)\s*(?:[:\-–—])?\s*(.*)$", re.I
)
ADDRESS_HEURISTIC_RE = re.compile(
    r"(?i)(?:\b(?:house\s*(?:no|number)?|h\.\s*no\.?|flat\s*(?:no|number)?|"
    r"plot\s*(?:no|number)?|near|district|distt?\.?|pin(?:\s*code)?|pincode|"
    r"post\s+office|village|tehsil)\b[^,;\n]{0,80}|"
    r"\b(?-i:[A-Z0-9])[A-Za-z0-9.-]*\s+(?:road|street|lane|nagar|colony|sector)\b(?![-\w])[^,;\n]{0,60})"
)

REG_LABEL_RE = re.compile(
    r"^\s*(?:registration(?:\s+number|\s+no\.?)?|reg\.?\s*(?:no|number)?|"
    r"medical\s+(?:council\s+)?registration|state\s+medical\s+council|"
    r"mci\s*/?\s*nmc\s+registration|isa\s*(?:number|no\.?)?|"
    r"professional\s+registration|license(?:\s+number|\s+no\.?)?)\b"
    r"\s*(?:[:\-–—])?\s*(.*)$", re.I
)

# Registration IDs are redacted even when the label/value occur inline.
REG_INLINE_RE = re.compile(
    r"(?i)\b(?:ISA\s*(?:No|Number)?\b|Registration\s*(?:No|Number)?\b|"
    r"Reg\.\s*(?:No|Number)?\b|Medical\s+(?:Council\s+)?Registration\b|"
    r"State\s+Medical\s+Council\b|MCI\s*/?\s*NMC\s+Registration\b|"
    r"Professional\s+Registration\b|License\s*(?:No|Number)?\b)"
    r"\s*[:\-–—]?\s*[A-Z0-9][A-Z0-9./\- ]{2,35}"
)

# --- Professional / government IDs: any wording, any line, all pages ------------------
_ID = r"(?:[A-Z]{1,6}[\s\-/.]*)?\d{3,}(?:[/\-]\d+)*[A-Z]?"
# Council numbers may carry several letter groups: "DMC/R/02384", "MP 29443", "HN 26086", "R-1234".
_ID2 = r"(?:(?-i:[A-Z]{1,6})[\s\-/.]*){0,3}\d{3,}(?:[/\-]\d+)*(?-i:[A-Z])?"
# "Reg. No.", "Regd.", "Registration No:", "UID" between the council name and the number.
_ID2_NOYEAR = r"(?:(?-i:[A-Z]{1,6})[\s\-/.]*){0,3}(?!(?:19|20)\d{2}\b(?!/\d))\d{3,}(?:[/\-]\d+)*(?-i:[A-Z])?"   # "CMC 2012" is a college+year
_REG_PREFIX = r"(?:(?:Regd?|Regn|Registration|Reg|UID|ID)(?![A-Za-z])\.?\s*(?:No\.?|Number|Num|#)?\s*[:\-–—#./]*\s*)?"
# Every Indian state/national council abbreviation: DMC, MMC, HMC, KMC, TNMC, APMC, UPMC, NMC, MCI ...
_COUNCIL_ABBR = r"(?-i:\b(?:[A-Z]{1,4}MC|NMC|MCI|NMR|SMC|DCI|INC|PCI))"
_REGWORD = r"(?:Regd?|Regn|Registration|Registered|Reg)"
REG_EXTRA_RES = [
    # "Regd. No. HN 26086", "Registration No: 12345", "Reg No - MH/2012/1234"
    re.compile(r"(?i)\b(?:Regd?|Regn|Registration|Reg)\.?\s*(?:No\.?|Number|Num|#)\s*[:\-–—.]?\s*" + _ID),
    # "Registration: 12345" (colon form)
    re.compile(r"(?i)\b(?:Regd?|Regn|Registration)\.?\s*[:\-–—]\s*" + _ID),
    # "Delhi Medical Council Regd. No. HN 26086", "Haryana Medical Council, 12345"
    re.compile(r"(?i)\b(?:[A-Za-z]+\s+){0,2}(?:Medical|Dental|Nursing|Pharmacy|State)\s+Council(?:\s+of\s+[A-Za-z]+)?"
               r"[\s,;:|\-–—]*(?:" + _REGWORD + r"\.?\s*(?:No\.?|Number|Num|#)?\s*[:\-–—.]?\s*)?" + _ID),
    # "NMC UID 12345", "MCI No: 54321", "NMR 12345"
    re.compile(r"(?i)\b(?:NMC|MCI|NMR|SMC|UID)\s*(?:UID|ID|Reg(?:istration)?\.?|No\.?|Number|#)?\s*[:\-–—#.]?\s*" + _ID),
    # Government identity numbers
    re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"),                                                  # PAN
    re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b"),                                                 # Aadhaar 4-4-4
    re.compile(r"(?i)\b(?:Aadhaar|Aadhar|Adhar)\s*(?:No\.?|Number|Card)?\s*[:\-–—#]?\s*\d[\d\s]{9,14}\d"),
    re.compile(r"(?i)\bPassport\s*(?:No\.?|Number)?\s*[:\-–—#]?\s*[A-Z]\d{7}\b"),
    re.compile(r"(?i)\b(?:Driving\s+Licen[cs]e|DL)\s*(?:No\.?|Number)?\s*[:\-–—#]?\s*[A-Z0-9][A-Z0-9\-/ ]{7,18}"),
    re.compile(r"(?i)\b(?:Voter\s*ID|EPIC)\s*(?:No\.?|Number|Card)?\s*[:\-–—#]?\s*[A-Z]{3}\d{7}"),
    re.compile(r"(?i)\b(?:UAN|PF\s*(?:No|Number)|ESIC?\s*(?:No|Number))\.?\s*[:\-–—#]?\s*\d{8,14}"),
    # ---- Council abbreviations: "DMC/R/02384", "(DMC)- 85778", "DMC Reg. No. 12345", "MMC 2012/05/1234",
    # "HMC-12345", "NMC UID 12345" - every state council ("...MC") in any punctuation style.
    re.compile(_COUNCIL_ABBR + r"\b[\s)\]]*[/\-–—:.#,]*\s*" + _REG_PREFIX + _ID2_NOYEAR),
    # "Delhi Medical Council (DMC/R/02384)", "Delhi Medical Council (DMC)- 85778", "Medical Council of India, 12345"
    re.compile(r"(?i)\b(?:[A-Za-z]+\s+){0,2}(?:Medical|Dental|Nursing|Pharmacy|State\s+Medical)\s+Council(?:\s+of\s+[A-Za-z]+)?"
               r"[\s,;:|\-–—]*(?:[\(\[][^\)\]\n]{1,40}[\)\]])?[\s,;:|\-–—.#]*" + _REG_PREFIX + r"(?:" + _ID2 + r")?"),
    # Slash-style registration numbers anywhere: "DMC/R/02384", "MH/2012/1234", "HN/26086"
    re.compile(r"\b(?-i:[A-Z]{2,6})(?:/(?-i:[A-Z]{1,4}))?/\d{3,}(?:/\d+)*\b"),
]
# --- Family details (father / mother / spouse ...) -------------------------------------------
FAMILY_LABEL_RE = re.compile(
    r"(?i)^\s*(?:father|mother|parents?|guardian|spouse|husband|wife|fathers?\s*/\s*husband(?:s)?)"
    r"(?:['’]s)?\s*(?:full\s+)?(?:name|occupation|profession|details?|designation|contact(?:\s+(?:no\.?|number))?)?"
    r"\s*(?:/\s*guardian)?\s*[:\-–—]\s*"
)
MARITAL_LABEL_RE = re.compile(r"(?i)^\s*marital\s+status\s*[:\-–—]\s*")
SPOUSE_WORD_RE = re.compile(r"(?i)^(?:spouse|husband|wife)(?:['’]s)?[,.;:]?$")
RELATION_INLINE_RE = re.compile(
    r"(?i)\b(?:s/o|d/o|w/o|h/o|c/o)\.?\s+(?:(?:dr|mr|mrs|ms|late|shri|smt|sri)\.?\s+)*"
    r"(?-i:[A-Z][A-Za-z.'’-]+(?:\s+[A-Z][A-Za-z.'’-]+){0,3})"       # Capitalised words only
)
_ANY_LABEL_RE = re.compile(r"^\s*[A-Za-z][A-Za-z ./'’()&-]{1,34}\s*:\s*\S?")

# label at the end of a line, value on the next line
REG_LABEL_ONLY_RE = re.compile(r"(?i)\b(?:Regd?|Regn|Registration|Reg)\.?\s*(?:No\.?|Number|Num|#)\s*[:\-–—.]?\s*$")
REG_VALUE_ONLY_RE = re.compile(r"^\s*" + _ID + r"\s*$", re.I)

NAME_TAIL_NOISE = {"curriculum", "vitae", "page", "cv", "resume", "of", "biodata"}

# Degrees / credentials written after a name ("Dr. Sudesh Kumar MBBS, MS, MCh").
DEGREE_TOKENS = {
    "mbbs", "md", "ms", "mch", "dm", "dnb", "mnams", "frcs", "mrcs", "fics", "facs", "fcps", "mrcp", "frcp",
    "mrcog", "frcog", "dgo", "dch", "dortho", "dmrd", "ddvl", "bds", "mds", "bams", "bhms", "bpt", "mpt",
    "phd", "msc", "bsc", "mba", "mph", "mmed", "ficcm", "ficcm", "fnb", "mcps", "dip", "frcr", "mrcpch",
}

# DOB is personal information even when it is not labeled as "address/contact".
DOB_RE = re.compile(
    r"(?i)\b(?:date\s+of\s+birth|dob)\s*[:\-–—]?\s*"
    r"(?:\d{1,2}(?:st|nd|rd|th)?\s+)?"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)?\s*"
    r"\d{1,2}(?:st|nd|rd|th)?[,\-/ ]+\d{2,4}\b"
)

# Invisible characters that Google Docs / Word / Canva exports sprinkle between words
# ("Dr PoonamBhasne\u200b"): they are part of the word for PyMuPDF and silently break every match.
_INVISIBLE_RE = re.compile("[\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u00ad\ufeff\u202a-\u202e]")
_SPACEY_RE = re.compile("[\u00a0\u2000-\u200a\u202f\u205f\u3000]")


def clean_text(text: str) -> str:
    return _SPACEY_RE.sub(" ", _INVISIBLE_RE.sub("", text or ""))


def clean_words_list(words) -> list:
    """PyMuPDF word tuples with invisible characters removed (words that were only invisible are dropped)."""
    out = []
    for w in words:
        t = clean_text(w[4]).strip()
        if not t:
            continue
        out.append(tuple(w[:4]) + (t,) + tuple(w[5:]))
    return out


def page_raw_words(page) -> list:
    return clean_words_list(page.get_text("words"))


class DetectionError(ValueError):
    """Raised when a CV cannot be processed automatically.

    `code` is machine readable, `missing` lists the fields the user can supply
    manually (name / mobile) and `hints` carries best guesses for the UI.
    """

    def __init__(self, code: str, message: str, missing=None, hints=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.missing = list(missing or [])
        self.hints = dict(hints or {})

    def __reduce__(self):                       # pickling (worker process -> web server) needs all constructor arguments
        return (DetectionError, (self.code, self.message, self.missing, self.hints))

    def as_detail(self) -> dict:
        return {"code": self.code, "message": self.message,
                "missing": self.missing, "hints": self.hints}


MAX_PAGES = 30

SOCIAL_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?(?:linkedin\.com|github\.com|facebook\.com|instagram\.com|"
    r"twitter\.com|x\.com|wa\.me|api\.whatsapp\.com|t\.me)/[^\s,;]+"
)

_CITIES = """
delhi new delhi noida greater noida gurgaon gurugram faridabad ghaziabad mumbai navi mumbai thane pune nagpur nashik
aurangabad solapur kolhapur bengaluru bangalore mysuru mysore mangaluru mangalore hubli belgaum belagavi chennai
coimbatore madurai salem tiruchirappalli trichy tirunelveli vellore hyderabad secunderabad warangal vijayawada
visakhapatnam vizag guntur tirupati kolkata howrah siliguri durgapur asansol kharagpur patna gaya muzaffarpur bhagalpur
ranchi jamshedpur dhanbad bokaro bhubaneswar cuttack rourkela puri raipur bhilai bilaspur durg bhopal indore gwalior
jabalpur ujjain sagar ahmedabad surat vadodara baroda rajkot bhavnagar jamnagar gandhinagar jaipur jodhpur udaipur kota
ajmer bikaner alwar bharatpur sikar lucknow kanpur varanasi banaras allahabad prayagraj agra meerut aligarh bareilly
moradabad gorakhpur mathura saharanpur jhansi dehradun haridwar rishikesh haldwani roorkee chandigarh mohali panchkula
ludhiana amritsar jalandhar patiala bathinda ambala karnal panipat rohtak hisar sonipat sonepat yamunanagar kurukshetra
shimla solan dharamshala jammu srinagar leh guwahati dibrugarh jorhat silchar shillong imphal aizawl kohima agartala
itanagar gangtok panaji margao goa kochi cochin thiruvananthapuram trivandrum kozhikode calicut thrissur kollam kannur
puducherry pondicherry port blair sri ganganagar
andhra arunachal assam bihar chhattisgarh gujarat haryana himachal jharkhand karnataka kerala madhya maharashtra manipur
meghalaya mizoram nagaland odisha orissa punjab rajasthan sikkim tamil telangana tripura uttar uttarakhand bengal
pradesh nadu ladakh lakshadweep andaman nicobar india dadra nagar haveli daman diu
west east north south central
""".split()
PLACE_WORDS = set(_CITIES)


@dataclass
class ProcessResult:
    pdf_bytes: bytes
    cv_code: str
    filename: str
    logs: dict
    report: dict = field(default_factory=dict)


def _is_id_token(tok: str) -> bool:
    """DOIs, PubMed/ISSN/ORCID ids and similar identifiers are digit-heavy but are not phone numbers:
    "10.1007/s43465-026-01915-x", "s43465-026-01915-x", "PMID:12345678", "ISSN-1234-5678"."""
    t = tok.strip(",;()[]<>\"'")
    if re.match(r"(?i)^(?:doi:?)?10\.\d{4,}/", t):
        return True
    core = re.sub(r"^[A-Za-z]+[:.\-]?(?=[\d+(])", "", t)            # "Mobile:8920680401" -> "8920680401"
    letters = re.findall(r"[A-Za-z]", core)
    if letters and len(re.findall(r"\d", core)) >= 6 and not re.fullmatch(r"(?i)\d[\d\s().+-]*(?:x\d+)?", core):
        return True
    return "/" in t and bool(letters)


def _match_in_id_token(text: str, m: re.Match) -> bool:
    a, b = m.span()
    while a > 0 and not text[a - 1].isspace():
        a -= 1
    while b < len(text) and not text[b].isspace():
        b += 1
    return _is_id_token(text[a:b])


def _normalize_one_phone(value: str) -> str:
    value = " ".join(t for t in value.split() if not _is_id_token(t))
    digits = re.sub(r"\D", "", value)
    if digits.startswith("00"):
        digits = digits[2:]
    # Indian +91/91/0 and international numbers: retain the final 10 digits.
    if len(digits) >= 10:
        candidate = digits[-10:]
        if candidate[0] in "6789":
            return candidate
    return ""


_PHONE_SPLIT_RE = re.compile(r"\s*(?:[|,;/&•·]|\bor\b|\band\b|\bemail\b|\be-?mail\b)\s*", re.I)


def normalize_phone(value: str) -> str:
    """First valid 10-digit mobile in the text.

    "# 91-9911264844, 8800116012" -> 9911264844 (the first number is the primary one)
    "9461626702 | Email: dhakadeepak98@gmail.com" -> 9461626702 (digits of the e-mail are ignored)"""
    value = EMAIL_RE.sub(" | ", value or "")
    value = re.sub(r"(?i)\b(?:https?://|www\.)\S+", " | ", value)
    for part in _PHONE_SPLIT_RE.split(value):
        got = _normalize_one_phone(part)
        if got:
            return got
    return _normalize_one_phone(value)


def clean_words(value: str) -> list[str]:
    return [w for w in re.sub(r"\s+", " ", value).strip().split(" ") if w]


def parse_title_and_name(name: str) -> tuple[str, str]:
    words = clean_words(name)
    title = ""
    if words:
        first = words[0]
        # Support both "Dr. Rohit" and OCR/PDF forms such as "Dr.DALBIR".
        glued = re.match(r"^(DR|MR|MRS|MS|PROF)\.(?=[A-Za-z])(.+)$", first, re.I)
        if glued:
            title = glued.group(1).upper() + "."
            words[0] = glued.group(2)
        elif TITLE_RE.match(first):
            title = first.upper()
            if title in {"DR", "MR", "MRS", "MS", "PROF"}:
                title += "."
            words.pop(0)
    return title, " ".join(words)


def generate_cv_code(original_name: str, original_mobile: str) -> str:
    title, name_without_title = parse_title_and_name(original_name)
    words = clean_words(name_without_title)
    if not words:
        raise ValueError("Unable to generate CV Code because candidate name was not detected.")
    mobile = normalize_phone(original_mobile)
    if not mobile:
        raise ValueError("Unable to generate CV Code because candidate mobile number was not detected.")
    initials = "".join(
        word[0].upper() for word in words
        if re.search(r"[A-Za-z]", word)
    )
    if not initials:
        raise ValueError("Unable to generate CV Code because candidate name initials could not be determined.")
    code = f"{title + ' ' if title else ''}{initials} {mobile[-4:]}"
    if re.match(r"^CV\d", code, re.I) or "UNKNOWN" in code.upper() or code.endswith(" 0000"):
        raise ValueError("CV Code generation failed; refusing to create a placeholder code.")
    return code


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def page_needs_ocr(page: fitz.Page) -> bool:
    """True for scans / image-only pages and pages that only carry a tiny text
    layer (stamp, footer) on top of a raster scan."""
    words = page_raw_words(page)
    if len(words) >= 40:
        return False
    if not words:
        return True
    try:
        covered = sum(r.get_area() for r in photo._embedded_image_rects(page))
    except Exception:
        covered = 0
    return covered / max(page.rect.get_area(), 1) > 0.6


def _ocr_store(page: fitz.Page) -> dict:
    doc = page.parent
    store = getattr(doc, "_cv_ocr_cache", None)
    if store is None:
        store = {}
        try:
            doc._cv_ocr_cache = store
        except Exception:
            pass
    return store


def clear_ocr_cache(doc: fitz.Document):
    try:
        doc._cv_ocr_cache = {}
    except Exception:
        pass


class _MergedTextPage:
    """Union of several OCR runs of one page (different resolutions read different things: a large, letter-spaced
    heading or an underlined e-mail is often missed at one resolution and read at another).
    Offers the three methods the pipeline uses: extractWORDS / extractText / search."""

    def __init__(self, pages: list):
        words = []
        for k, tp in enumerate(pages):
            for w in clean_words_list(tp.extractWORDS()):
                r = fitz.Rect(w[:4])
                dup = False
                for e in words:
                    er = fitz.Rect(e[:4])
                    inter = (r & er).get_area()
                    if inter > 0.4 * min(r.get_area(), er.get_area(), max(r.get_area(), 1e-6) * 10):
                        dup = True
                        break
                if not dup:
                    words.append((w[0], w[1], w[2], w[3], w[4], w[5] + 10000 * k, w[6], w[7]))
        self._words = words

    def extractWORDS(self):
        return list(self._words)

    def extractText(self):
        rows = {}
        for w in sorted(self._words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
            rows.setdefault(round(((w[1] + w[3]) / 2) / 4), []).append(w[4])
        return "\n".join(" ".join(v) for _, v in sorted(rows.items()))

    def search(self, text):
        target = re.sub(r"[^a-z0-9]", "", clean_text(text).lower())
        if len(target) < 3:
            return []
        groups = {}
        for w in self._words:
            groups.setdefault((w[5], w[6]), []).append(w)
        out = []
        for ws in groups.values():
            ws.sort(key=lambda w: w[0])
            norm = [re.sub(r"[^a-z0-9]", "", w[4].lower()) for w in ws]
            for i in range(len(ws)):
                acc = ""
                for j in range(i, len(ws)):
                    acc += norm[j]
                    if acc == target:
                        sel = ws[i:j + 1]
                        out.append(fitz.Rect(min(w[0] for w in sel), min(w[1] for w in sel),
                                             max(w[2] for w in sel), max(w[3] for w in sel)))
                        break
                    if not target.startswith(acc):
                        break
        return out


_MEM = photo.memory_limit_mb()
OCR_MAX_DPI = int(os.getenv("OCR_MAX_DPI", "200" if (_MEM is not None and _MEM < 1000) else "250"))       # 300 reads tiny print better but needs more RAM
OCR_SLOW_PAGE_S = float(os.getenv("OCR_SLOW_PAGE_S", "18"))      # a page slower than this => lower dpi for the others
_OCR_STATE = {"slow": False, "rescue": True, "pic_used": 0.0}
SOFT_DEADLINE_S = float(os.getenv("JOB_SOFT_DEADLINE_S", "110"))  # no *extra* passes once a job is older than this
OCR_EXTRA_PASSES = int(os.getenv("OCR_EXTRA_PASSES", "0"))     # 1 = read scans twice (needs >= 1 GB RAM)



class _WordsPage:
    """Minimal textpage made of ready-made words (used for the header re-read)."""

    def __init__(self, words):
        self._w = list(words)

    def extractWORDS(self):
        return list(self._w)


def tsv_to_words(tsv: str, x0: float, y0: float, scale: float, min_conf: float = 30.0, block_base: int = 900) -> list:
    """Tesseract TSV output -> PyMuPDF-style word tuples in page coordinates (scale = pixels per point)."""
    words = []
    for row in tsv.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5":
            continue
        text = c[11].strip()
        try:
            conf = float(c[10])
            left, top, w, h = (float(c[i]) for i in (6, 7, 8, 9))
            blk, par, ln, wd = int(c[2]), int(c[3]), int(c[4]), int(c[5])
        except ValueError:
            continue
        if not text or conf < min_conf or w <= 0 or h <= 0:
            continue
        words.append((x0 + left / scale, y0 + top / scale, x0 + (left + w) / scale, y0 + (top + h) / scale,
                      text, block_base + blk * 10 + par, ln, wd))
    return words


def header_rescue_words(page, frac: float = 0.38, dpi: int = 250) -> list:
    """Second, independent read of the top of a scanned page.

    The big, light-coloured heading with the candidate's name is the thing OCR misses most often. Reading only the
    top part (small image, so cheap) in grey-scale at 300 dpi with sparse-text mode finds it reliably."""
    import subprocess
    import tempfile
    try:
        clip = fitz.Rect(0, 0, page.rect.width, page.rect.height * frac)
        pix = page.get_pixmap(clip=clip, dpi=dpi, colorspace=fitz.csGRAY)
        scale = pix.width / max(clip.width, 1.0)
        out = []
        with tempfile.TemporaryDirectory() as td:
            png = os.path.join(td, "hdr.png")
            pix.save(png)
            del pix
            r = subprocess.run(["tesseract", png, "stdout", "--psm", "11", "-l", "eng", "tsv"],
                               capture_output=True, text=True, timeout=120)
            out = tsv_to_words(r.stdout, clip.x0, clip.y0, scale)
        return out
    except Exception as exc:                             # a rescue must never break the normal path
        logger.warning("header re-read failed: %s", exc)
        return []


def _header_has_name(page, tp) -> bool:
    H = page.rect.height
    for line in line_items(page, tp):
        if line["rect"].y0 > H * 0.35:
            continue
        t = clean_name_text(line["text"])
        if looks_like_name(t) or looks_like_single_name(t):
            return True
    return False



class _LayerWords:
    """The words of a page's real text layer, in the same shape as an OCR textpage."""

    def __init__(self, page):
        self._w = list(page.get_text("words"))

    def extractWORDS(self):
        return list(self._w)


IMG_OCR_MAX_IMAGES = int(os.getenv("IMG_OCR_MAX_IMAGES", "16"))
IMG_OCR_BUDGET_S = float(os.getenv("IMG_OCR_BUDGET_S", "40"))
IMG_OCR_TOTAL_S = float(os.getenv("IMG_OCR_TOTAL_S", "70"))     # for one whole CV (all pages and checks)


def flatten_annotations(doc: fitz.Document) -> int:
    """Turn annotations (FreeText text boxes added by PDF editors, stamps, form fields) into ordinary page content.

    Such text lives outside the page's text layer, so detection could not see it and redaction could not erase it -
    a candidate's name or registration number typed into a text box stayed visible (and stayed readable in the
    annotation's own /Contents). After flattening it is normal text like everything else. Returns how many
    annotations were flattened."""
    count = 0
    try:
        for page in doc:
            count += sum(1 for a in (page.annots() or []) if a.type[0] != fitz.PDF_ANNOT_LINK)
    except Exception:
        count = 0
    try:
        has_widgets = any(True for page in doc for _ in (page.widgets() or []))
    except Exception:
        has_widgets = False
    if not count and not has_widgets:
        return 0
    try:
        doc.bake(annots=True, widgets=True)             # PyMuPDF >= 1.22
        logger.info("flattened %s annotation(s)%s", count, " and form fields" if has_widgets else "")
        return count
    except Exception as exc:
        logger.warning("bake() failed (%s) - flattening annotations one by one", exc)
    done = 0
    for page in doc:
        for a in list(page.annots() or []):
            try:
                if a.type[0] == fitz.PDF_ANNOT_LINK:
                    continue
                rect = fitz.Rect(a.rect)
                pix = a.get_pixmap(dpi=250, alpha=True)
                page.delete_annot(a)
                page.insert_image(rect, pixmap=pix, overlay=True)   # becomes picture text -> read by picture-text OCR
                done += 1
            except Exception as exc:
                logger.warning("could not flatten annotation on page %s: %s", page.number + 1, exc)
                try:
                    page.delete_annot(a)                         # never leave the original text behind
                except Exception:
                    pass
    return done


def image_text_candidates(page) -> list:
    """Small, wide pictures that can be 'text as image' (Naukri / Canva style CVs draw the name, headings and table
    cells as little pictures, so the text layer is empty there). Photos (large, squarish) are skipped."""
    out = []
    try:
        infos = page.get_image_info()
    except Exception:
        return out
    area_page = max(page.rect.get_area(), 1.0)
    for im in infos:
        try:
            r = fitz.Rect(im["bbox"]) & page.rect
        except Exception:
            continue
        if r.is_empty or r.get_area() < 100 or r.get_area() > 0.30 * area_page or r.width < 14 or r.height < 5:
            continue
        if r.width > 50 and r.height > 50 and 0.7 < r.width / r.height < 1.45:
            continue                                     # photo / logo
        if any(abs(r.x0 - o.x0) < 1 and abs(r.y0 - o.y0) < 1 and abs(r.x1 - o.x1) < 1 and abs(r.y1 - o.y1) < 1 for o in out):
            continue
        out.append(r)
    out.sort(key=lambda r: (round(r.y0), r.x0))
    return out[:IMG_OCR_MAX_IMAGES]


def image_text_words(page) -> list:
    """OCR only the small pictures of a page that has a text layer, so text that exists only as a picture (name,
    registration number, qualification cells) becomes visible to detection and redaction."""
    import subprocess
    import tempfile

    cands = image_text_candidates(page)
    if not cands or not tesseract_available():
        return []
    started = time.monotonic()
    words: list = []
    allowed = min(IMG_OCR_BUDGET_S, IMG_OCR_TOTAL_S - _OCR_STATE["pic_used"])
    if allowed <= 3:
        return []
    with tempfile.TemporaryDirectory() as td:
        for k, r in enumerate(cands):
            if time.monotonic() - started > allowed:
                logger.warning("picture-text OCR stopped after %.0fs on page %s", IMG_OCR_BUDGET_S, page.number + 1)
                break
            try:
                clip = fitz.Rect(r.x0 - 4, r.y0 - 4, r.x1 + 4, r.y1 + 4) & page.rect
                pix = page.get_pixmap(clip=clip, dpi=300, colorspace=fitz.csGRAY)
                try:
                    if pix.is_unicolor:
                        continue                         # blank picture (a line, a box, a shadow)
                except Exception:
                    pass
                scale = pix.width / max(clip.width, 1.0)
                png = os.path.join(td, f"c{k}.png")
                pix.save(png)
                del pix
                psm = "7" if clip.height < 26 else "6"
                res = subprocess.run(["tesseract", png, "stdout", "--psm", psm, "-l", "eng", "tsv"],
                                     capture_output=True, text=True, timeout=45)
                for w in tsv_to_words(res.stdout, clip.x0, clip.y0, scale, min_conf=45.0, block_base=3000 + k * 20):
                    if re.search(r"[A-Za-z0-9]", w[4]):
                        words.append(w)
            except Exception as exc:                     # one unreadable picture must not stop the CV
                logger.warning("picture-text OCR failed on page %s: %s", page.number + 1, exc)
    _OCR_STATE["pic_used"] += time.monotonic() - started
    logger.info("picture-text OCR page %s: %s picture(s) -> %s word(s) in %.1fs",
                page.number + 1, len(cands), len(words), time.monotonic() - started)
    return words


def get_ocr_textpage(page: fitz.Page):
    """OCR textpage for scanned pages, None for pages with a real text layer.

    Results are cached per page so a multi-step pipeline OCRs each page once.
    Scanned pages are read at two resolutions and merged (see _MergedTextPage).
    """
    store = _ocr_store(page)
    if page.number in store:
        return store[page.number]
    tp = None
    if page_needs_ocr(page):
        if not tesseract_available():
            raise DetectionError(
                "OCR_UNAVAILABLE",
                "This CV is a scanned/image PDF but the OCR engine (Tesseract) is not installed on the server.",
            )
        dpi = int(max(150, min(OCR_MAX_DPI, 2600 / (page.rect.width / 72))))
        if _OCR_STATE["slow"]:
            dpi = 150                                   # slow host: cost grows with dpi^2, so read the rest lighter
        _t0 = time.monotonic()
        try:
            tp = page.get_textpage_ocr(language="eng", dpi=dpi, full=True)
            _dt = time.monotonic() - _t0
            logger.info("OCR page %s at %s dpi took %.1fs", page.number + 1, dpi, _dt)
            if _dt > OCR_SLOW_PAGE_S:
                _OCR_STATE["slow"] = True
        except Exception as exc:
            logger.warning("OCR failed on page %s: %s", page.number + 1, exc)
            raise DetectionError("OCR_FAILED", f"OCR could not read this scanned CV: {exc}")
        if page.number == 0 and _OCR_STATE["rescue"]:
            hdr = header_rescue_words(page)
            logger.info("name-like heading not found by OCR; header re-read gave %s words", len(hdr))
            if hdr:
                try:
                    tp = _MergedTextPage([tp, _WordsPage(hdr)])
                except Exception:
                    logger.exception("merging header words failed")
        extra = []
        for k in range(OCR_EXTRA_PASSES):
            alt = max(150, int(dpi * 0.66)) if k == 0 else int(dpi * 1.33)      # 200 dpi: a second look that stays light on RAM
            try:
                extra.append(page.get_textpage_ocr(language="eng", dpi=alt, full=True))
            except Exception as exc:          # the extra pass only adds recall; never fail because of it
                logger.warning("extra OCR pass (%s dpi) failed on page %s: %s", alt, page.number + 1, exc)
        if extra:
            try:
                tp = _MergedTextPage([tp] + extra)
            except Exception:
                logger.exception("merging OCR passes failed")
    else:
        try:
            pic = image_text_words(page)
            if pic:
                tp = _MergedTextPage([_LayerWords(page), _WordsPage(pic)])
        except Exception:
            logger.exception("picture-text OCR failed - continuing with the text layer only")
            tp = None
    store[page.number] = tp
    return tp


def _is_credential_line(text: str) -> bool:
    """"( MS Ortho, DNB Ortho, MNAMS" / "MBBS )" / "MD, DM": qualifications under a name are
    not part of the name and must never be merged into it."""
    t = text.strip()
    if t.startswith("("):
        return True
    toks = [re.sub(r"[^a-z]", "", w.lower()) for w in t.split()]
    return any(tok in DEGREE_TOKENS for tok in toks if tok)


def _is_letterspaced(words: list) -> bool:
    """Headings like "D r . M a s o o d" (expanded character spacing) arrive from the
    PDF as one word per letter."""
    return len(words) >= 8 and sum(1 for w in words if len(w[4]) == 1) >= 0.7 * len(words)


def merge_letterspaced(words: list) -> list:
    """Re-join single-letter words of one visual line into real words using the
    horizontal gaps (letter gap ~ constant, word gap clearly larger)."""
    ws = sorted(words, key=lambda w: (w[0], w[1]))
    if not _is_letterspaced(ws):
        return ws
    gaps = sorted(ws[i + 1][0] - ws[i][2] for i in range(len(ws) - 1))
    med = gaps[len(gaps) // 2]
    thr = max(1.7 * max(med, 0.5), med + 2.0)
    groups, cur = [], [ws[0]]
    for prev, w in zip(ws, ws[1:]):
        if w[0] - prev[2] > thr:
            groups.append(cur)
            cur = [w]
        else:
            cur.append(w)
    groups.append(cur)
    return [
        (min(w[0] for w in g), min(w[1] for w in g), max(w[2] for w in g), max(w[3] for w in g),
         "".join(w[4] for w in g), g[0][5], g[0][6], g[0][7])
        for g in groups
    ]


def regroup_letterspaced(words: list) -> list:
    """Find visual rows made of single-letter words (expanded character spacing,
    whatever block/line ids the PDF generator gave them) and re-join them into real
    words that all share one (block, line) id, so the row behaves like normal text."""
    if sum(1 for w in words if len(w[4]) == 1) < 8:
        return words
    order = sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    rows: list[list] = []
    for w in order:
        cy, h = (w[1] + w[3]) / 2, max(w[3] - w[1], 1.0)
        if rows:
            last = rows[-1]
            lcy = sum((x[1] + x[3]) / 2 for x in last) / len(last)
            if abs(cy - lcy) <= 0.5 * min(h, max(last[0][3] - last[0][1], 1.0)):
                last.append(w)
                continue
        rows.append([w])
    out = []
    for row in rows:
        row.sort(key=lambda w: w[0])
        if _is_letterspaced(row):
            merged = merge_letterspaced(row)
            blk, ln = row[0][5], row[0][6]
            out.extend((m[0], m[1], m[2], m[3], m[4], blk, ln, m[7]) for m in merged)
        else:
            out.extend(row)
    return out


def page_words(page: fitz.Page, textpage=None) -> list:
    """All words of the page (text layer or OCR), letter-spaced headings merged."""
    src = clean_words_list(textpage.extractWORDS()) if textpage is not None else page_raw_words(page)
    return regroup_letterspaced(src)


def line_items(page: fitz.Page, textpage=None) -> list[dict]:
    """
    Return logical PDF text lines built from PyMuPDF word coordinates.
    This is much more reliable than page.get_text('blocks') for CVs with
    labels in one column and values in another.
    """
    groups = {}
    words_source = regroup_letterspaced(clean_words_list(textpage.extractWORDS()) if textpage is not None else page_raw_words(page))
    for w in words_source:
        x0, y0, x1, y1, text, block, line, word = w
        key = (block, line)
        groups.setdefault(key, []).append(w)

    result = []
    pieces = []
    for _, words in groups.items():
        words = sorted(words, key=lambda x: (x[0], x[1]))
        # Some generators (iOS/Quartz, Canva, OCR) return the left and right column of a 2-column CV as ONE
        # line ("D-201, PRESIDENT   (AIIMS Rishikesh)"). Cut such lines at wide gaps so each column is its own line.
        gap_limit = 3.0 if textpage is not None else 4.5
        cur = [words[0]]
        for prev, w in zip(words, words[1:]):
            h = max(prev[3] - prev[1], w[3] - w[1], 1.0)
            if w[0] - prev[2] > gap_limit * h:
                pieces.append(cur)
                cur = [w]
            else:
                cur.append(w)
        pieces.append(cur)
    for words in pieces:
        text = " ".join(w[4] for w in words).strip()
        if not text:
            continue
        rect = fitz.Rect(
            min(w[0] for w in words),
            min(w[1] for w in words),
            max(w[2] for w in words),
            max(w[3] for w in words),
        )
        result.append({"text": text, "rect": rect, "words": words})
    result.sort(key=lambda x: (x["rect"].y0, x["rect"].x0))
    return _join_label_value_cells(result)


def _value_is_below(label: dict, lines: list[dict]) -> bool:
    """Sidebar layout: "ADDRESS:" with its value on the lines BELOW (left-aligned under the label), while the text to
    the right of it belongs to the other column. A table label, in contrast, is followed by another label."""
    if not label["text"].rstrip().endswith(":"):
        return False
    r = label["rect"]
    for b in lines:
        br = b["rect"]
        if b is label or abs(br.x0 - r.x0) > 8:
            continue
        gap = br.y0 - r.y1
        if 0 <= gap <= 1.8 * max(r.height, 6.0):
            t = b["text"].strip()
            return bool(t) and not t.endswith(":") and not _hard_stop_line(t)      # ALL-CAPS address lines are values
    return False


def _join_label_value_cells(lines: list[dict]) -> list[dict]:
    """Table-style CVs ("Full Name:" | "Dr. Neha R. Chavan", "Date of Birth" | ": 06/01/1998")
    are returned by some PyMuPDF versions as separate lines. Re-join a label cell with
    the value cell on the same visual row (label ends with ":" or the value starts with ":")
    so the label/value rules behave the same on every PyMuPDF version."""
    if len(lines) < 2:
        return lines
    rows: list[list[dict]] = []
    for l in lines:
        for row in rows:
            r0 = row[0]["rect"]
            overlap = min(l["rect"].y1, r0.y1) - max(l["rect"].y0, r0.y0)
            if overlap >= 0.6 * min(l["rect"].height, r0.height):
                row.append(l)
                break
        else:
            rows.append([l])
    out: list[dict] = []
    for row in rows:
        row.sort(key=lambda l: l["rect"].x0)
        merged = [row[0]]
        for l in row[1:]:
            prev = merged[-1]
            gap = l["rect"].x0 - prev["rect"].x1
            if (prev["text"].rstrip().endswith(":") or l["text"].lstrip().startswith(":")) and 0 <= gap <= 260 \
                    and not _value_is_below(prev, lines):
                words = sorted(prev["words"] + l["words"], key=lambda w: (w[0], w[1]))
                merged[-1] = {
                    "text": " ".join(w[4] for w in words).strip(),
                    "rect": fitz.Rect(prev["rect"]) | l["rect"],
                    "words": words,
                }
            else:
                merged.append(l)
        out.extend(merged)
    out.sort(key=lambda x: (x["rect"].y0, x["rect"].x0))
    return out


def padded_rect(page: fitz.Page, rect: fitz.Rect, px=2, py=1.5) -> fitz.Rect:
    return fitz.Rect(
        max(0, rect.x0-px),
        max(0, rect.y0-py),
        min(page.rect.width, rect.x1+px),
        min(page.rect.height, rect.y1+py),
    )


def search_rects(page: fitz.Page, text: str, textpage=None) -> list[fitz.Rect]:
    """Case-insensitive text search that works on text layers and OCR textpages.

    (page.search_for(textpage=...) insists on the very same Page object that
    created the textpage, which breaks once pages are re-fetched; searching the
    textpage directly avoids that.)"""
    if textpage is not None:
        return [fitz.Rect(q.rect) if hasattr(q, 'rect') else fitz.Rect(q) for q in textpage.search(text)]
    found = [fitz.Rect(r) for r in page.search_for(clean_text(text))]
    return found or compact_word_search(page, text)


def compact_word_search(page: fitz.Page, text: str) -> list[fitz.Rect]:
    """Fallback for text that page.search_for() cannot find because the PDF carries invisible characters or odd
    spacing: compare space/punctuation-free text over runs of consecutive words of one visual line."""
    target = re.sub(r"[^a-z0-9]", "", clean_text(text).lower())
    if len(target) < 3:
        return []
    out = []
    for line in line_items(page):
        ws = line["words"]
        norm = [re.sub(r"[^a-z0-9]", "", w[4].lower()) for w in ws]
        for i in range(len(ws)):
            acc = ""
            for j in range(i, len(ws)):
                acc += norm[j]
                if acc == target:
                    sel = ws[i:j + 1]
                    out.append(fitz.Rect(min(w[0] for w in sel), min(w[1] for w in sel),
                                         max(w[2] for w in sel), max(w[3] for w in sel)))
                    break
                if not target.startswith(acc):
                    break
    return out


def rects_for_text(page: fitz.Page, text: str, textpage=None) -> list[fitz.Rect]:
    if not text:
        return []
    return [padded_rect(page, r) for r in search_rects(page, text, textpage)]


def visual_row_matches(page: fitz.Page, pattern: re.Pattern, textpage) -> list[tuple[str, fitz.Rect]]:
    """OCR fallback: cluster words into visual rows (by vertical overlap), strip
    spaces and run the regex. Returns (matched_text, rect) pairs."""
    words = sorted(clean_words_list(textpage.extractWORDS()), key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    rows = []
    for w in words:
        cy = (w[1] + w[3]) / 2
        for row in rows:
            if abs(row["cy"] - cy) <= 0.6 * max(row["h"], w[3] - w[1]):
                row["words"].append(w)
                break
        else:
            rows.append({"cy": cy, "h": w[3] - w[1], "words": [w]})
    out = []
    for row in rows:
        ws_all = sorted(row["words"], key=lambda w: w[0])
        # A visual row of a 2-column CV holds two unrelated texts. Cut it at wide gaps so a pattern can never
        # run from the left column into the right one (that wiped neighbouring sentences).
        segments, cur = [], [ws_all[0]]
        for prev, w in zip(ws_all, ws_all[1:]):
            h = max(prev[3] - prev[1], w[3] - w[1], 1.0)
            if w[0] - prev[2] > 2.2 * h:
                segments.append(cur)
                cur = [w]
            else:
                cur.append(w)
        segments.append(cur)
        for ws in segments:
            compact, spans = "", []
            for w in ws:
                spans.append((len(compact), len(compact) + len(w[4]), w))
                compact += w[4]
            for m in pattern.finditer(compact):
                sel = [w for a, b, w in spans if b > m.start() and a < m.end()]
                if sel:
                    r = fitz.Rect(min(w[0] for w in sel), min(w[1] for w in sel),
                                  max(w[2] for w in sel), max(w[3] for w in sel))
                    out.append((m.group(0), padded_rect(page, r)))
    return out


def rects_for_visual_rows_compact(page: fitz.Page, pattern: re.Pattern, textpage) -> list[fitz.Rect]:
    return [r for _, r in visual_row_matches(page, pattern, textpage)]


def contact_location_rects(page: fitz.Page, lines: list[dict]) -> list[fitz.Rect]:
    """City/state in the header contact block without a label, e.g. a map-pin
    icon + "Jaipur", or "Siliguri, West Bengal, India | email | phone".
    Lines are split into segments at | • · – separators; a segment made *entirely*
    of place words is removed. Only the top 30% of the page is considered, so
    job locations lower in the CV are untouched."""
    out = []
    limit = page.rect.height * 0.30
    for line in lines:
        if line["rect"].y0 > limit:
            continue
        segments, cur = [], []
        for w in line["words"]:
            tok = re.sub(r"[^a-z]", "", w[4].lower())
            if not tok:                       # separator such as | • – or an icon glyph
                if cur:
                    segments.append(cur)
                cur = []
            else:
                cur.append((tok, w))
        if cur:
            segments.append(cur)
        for seg in segments:
            if 1 <= len(seg) <= 6 and all(t in PLACE_WORDS for t, _ in seg):
                for _, w in seg:
                    out.append(padded_rect(page, fitz.Rect(w[:4])))
    return out


def rects_for_regex_lines(page: fitz.Page, pattern: re.Pattern, textpage=None) -> list[fitz.Rect]:
    """
    Regex over every logical text line, then map each match back to the
    exact words covered by the match. This catches values in any page,
    not just page 1.
    """
    out = []
    for line in line_items(page, textpage):
        text = line["text"]
        for match in pattern.finditer(text):
            start, end = match.span()
            cursor = 0
            selected = []
            for w in line["words"]:
                word = w[4]
                ws = cursor
                we = cursor + len(word)
                # account for the single separator inserted between words
                if we > start and ws < end:
                    selected.append(w)
                cursor = we + 1
            if selected:
                r = fitz.Rect(
                    min(w[0] for w in selected),
                    min(w[1] for w in selected),
                    max(w[2] for w in selected),
                    max(w[3] for w in selected),
                )
                out.append(padded_rect(page, r))
    return out


BAD_NAME_RE = re.compile(
    r"\b(?:name|candidate|full|curriculum|vitae|vite|resume|cv|profile|objective|summary|experience|education|"
    r"skills?|anesthesia|anaesthesia|critical|care|professional|mobile|e-?mail|location|address|phone|contact|"
    r"page|personal|details|qualifications?|hospital|college|collage|university|institute|clinic|medical|medicine|"
    r"department|consultant|resident|specialist|physician|surgeon|surgery|senior|junior|registrar|intern|"
    r"internship|fellow|fellowship|lecturer|professor|assistant|associate|certified|licensed|registered|"
    r"references?|declaration|awards?|publications?|achievements?|training|activities|honou?rs|interests|"
    r"languages?|projects?|dob|date|birth|gender|nationality|marital|status|father|mother|husband|wife|"
    r"work|history|career|employment|summary|about|me|present|current|links?|social|linkedin|github|"
    r"\w+ologist|\w+iatrist|\w+ician|\w+ologists|"
    r"apartments?|apt|flats?|road|rd|street|lane|nagar|colony|sector|vihar|enclave|marg|tower|towers|society|"
    r"obstetrics|obstetric|gynaecology|gynecology|gynaecological|gynecological|laparoscopy|fellowship|surgery|surgical|anaesthesia|anesthesia|paediatrics|pediatrics|orthopaedics|orthopedics|radiology|cardiology|dermatology|india|indian|attached|government|govt|hospitals|colleges|universities|institutes|clinics|centre|centres|centers?|research|sciences?|health|healthcare|ward|unit|residency|heights|plot|block|phase|extension|village|district|tehsil|pincode|opposite|opp|near|behind|school)\b",
    re.I,
)
NAME_STOP_FILE_WORDS = {
    "cv", "resume", "updated", "update", "final", "new", "latest", "copy", "doc", "docx", "pdf", "profile",
    "curriculum", "vitae", "scan", "scanned", "file", "version", "dr", "mr", "mrs", "ms", "prof", "my", "the",
    "of", "and", "for", "medical", "doctor", "cvs", "resumes", "image", "img", "whatsapp", "download",
    "naukri", "monster", "shine", "indeed", "linkedin", "timesjobs", "apna", "foundit",
    "col", "colonel", "maj", "major", "gen", "capt", "captain", "brig", "retd", "ret", "retired", "lt", "cdr", "surg",
}


RANK_RE = re.compile(
    r"^(?:(?:lt\.?\s*)?(?:col|colonel|maj|major|gen|general|brig|brigadier|capt|captain|cdr|cmdr|commander|surg|"
    r"sqn\s*ldr|wg\s*cdr|gp\s*capt|air\s*cmde|lt|lieutenant|subedar|hony|honorary)\b\.?\s*)+",
    re.I,
)
RETIRED_RE = re.compile(r"\(?\s*\b(?:retd|ret|retired|rtd)\b\.?\s*\)?", re.I)
BRACKET_TITLE_RE = re.compile(r"\(\s*(dr|prof|mr|mrs|ms)\s*\.?\s*\)", re.I)


_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def cut_credentials(text: str) -> str:
    """"Dr. Deepak Dhakad, MBBS, MD (General Medicine)" -> "Dr. Deepak Dhakad".
    Everything from the first degree token (after at least the name itself) is not part of the name."""
    words = text.split()
    title, _ = parse_title_and_name(words[0]) if words else ("", "")
    start = 1 if title or (words and TITLE_RE.match(words[0])) else 2
    for i in range(start, len(words)):
        if re.sub(r"[^a-z]", "", words[i].lower()) in DEGREE_TOKENS and words[i][:1].isupper():
            return " ".join(words[:i])
    return text


def split_glued_name(text: str) -> str:
    """"Dr PoonamBhasne" / "PoonamBhasne" (a space lost by the PDF generator) -> "Dr Poonam Bhasne".
    Only a name that would otherwise be a single glued word is split (so "McDonald" in "John McDonald" is kept)."""
    title, body = parse_title_and_name(text)
    toks = body.split()
    if len(toks) == 1 and re.fullmatch(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+", toks[0]):
        body = _CAMEL_RE.sub(" ", toks[0])
        return f"{title} {body}".strip() if title else body
    return text


def clean_name_text(text: str) -> str:
    # "Dr. Deepak Dhakad, MBBS, MD (General Medicine)": drop the credentials *before* punctuation is stripped.
    m = re.match(r"^(.{3,60}?)\s*[,|]\s*(?:\(?\s*)?([A-Za-z.]+)", text.strip())
    if m and re.sub(r"[^a-z]", "", m.group(2).lower()) in DEGREE_TOKENS:
        text = m.group(1)
    t = re.sub(r"(?i)\bcurriculum\s+vitae\b", " ", text)                    # running header "Name  Curriculum Vitae  Page | 1"
    t = re.sub(r"(?i)\bpage\s*(?:[|:\-]\s*)?\d+(?:\s*(?:of|/)\s*\d+)?", " ", t)
    t = BRACKET_TITLE_RE.sub(lambda m: m.group(1) + ".", t)  # "(DR.)" -> "DR."
    t = RETIRED_RE.sub(" ", t)                                  # "(RETD.)" -> ""
    t = re.sub(r"[|_•·\\/\[\]{}()<>@#*~^`=+:;,\"“”]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—.")
    # "DR. R. LAKSHMI SINDHUJA-CV", "Resume of Amit Sharma", "CV - Amit Sharma"
    t = re.sub(r"(?i)^(?:cv|resume|curriculum\s+vitae|biodata)\s*(?:of|[:\-–—])\s*", "", t)
    t = re.sub(r"(?i)[\s\-–—_:]*\b(?:cv|resume|curriculum\s+vitae|biodata)\b\s*$", "", t).strip(" -–—.")
    m = RANK_RE.match(t)
    if m and len(t[m.end():].split()) >= 2:                     # keep "Major Singh"
        t = t[m.end():].strip()
    return split_glued_name(cut_credentials(strip_trailing_degrees(t)))


def strip_trailing_degrees(t: str) -> str:
    """"Dr. Sudesh Kumar MBBS MS MCh" -> "Dr. Sudesh Kumar" (credentials are not part of the name)."""
    words = t.split()
    while len(words) > 2 and re.sub(r"[^a-z]", "", words[-1].lower()) in DEGREE_TOKENS:
        words.pop()
    return " ".join(words)


def looks_like_name(text: str) -> bool:
    t = clean_name_text(text)
    if not t or len(t) > 70 or any(ch.isdigit() for ch in t):
        return False
    if BAD_NAME_RE.search(t):
        return False
    first = t.split()[0]
    if re.sub(r"[^a-z]", "", first.lower()) in DEGREE_TOKENS and not first.endswith("."):
        return False                      # "MS Orthopaedics", "MD Medicine": a degree, not "Ms." the title
    toks = [re.sub(r"[^a-z]", "", w.lower()) for w in t.split()]
    if toks and all(tok in PLACE_WORDS for tok in toks if tok):
        return False                      # "Gwalior, Madhya Pradesh"
    title, body = parse_title_and_name(t)
    words = clean_words(body)
    n = len(words)
    if not ((2 <= n <= 6) or (title and 1 <= n <= 6)):
        return False
    for w in words:
        if not re.fullmatch(r"[A-Za-z][A-Za-z.'’-]*", w):
            return False
        if not w[0].isupper():
            return False
    alpha = re.sub(r"[^A-Za-z]", "", body)
    return len(alpha) >= 5 and any(len(re.sub(r"[^A-Za-z]", "", w)) >= 3 for w in words)


SINGLE_NAME_STOP = {"cv", "resume", "curriculum", "vitae", "biodata", "profile", "summary", "contact", "about", "page"}


def looks_like_single_name(text: str) -> bool:
    """One-word names such as the large "MAYANK" at the top of a modern CV.
    Only a *candidate*: _rank_candidates additionally demands prominence."""
    t = clean_name_text(text)
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’-]{2,24}", t):
        return False
    low = t.lower()
    if low in SINGLE_NAME_STOP or low in PLACE_WORDS or low in DEGREE_TOKENS or BAD_NAME_RE.search(t):
        return False
    return t[0].isupper()


def _is_name_candidate(text: str) -> bool:  # backwards compatible alias
    return looks_like_name(text)


def filename_name_hints(filename: str) -> list[str]:
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", filename or "")
    toks = [t.lower() for t in re.split(r"[^A-Za-z]+", stem) if len(t) >= 3]
    return [t for t in toks if t not in NAME_STOP_FILE_WORDS]


def _email_local_hints(doc: fitz.Document) -> list[str]:
    out = []
    for page in list(doc)[:2]:
        try:
            tp = get_ocr_textpage(page)
        except DetectionError:
            tp = None
        text = " ".join(l["text"] for l in line_items(page, tp))
        for m in EMAIL_RE.finditer(text.replace(" @ ", "@")):
            out.append(m.group(0).split("@")[0].lower())
    return out


def _name_candidates(doc: fitz.Document, max_pages=2):
    """Collect header-ish lines that look like a person's name, with the
    visual prominence (font size / OCR line height) used for ranking."""
    cands = []
    for pno, page in enumerate(doc):
        if pno >= max_pages:
            break
        H = page.rect.height
        tp = get_ocr_textpage(page)
        if tp is not None:
            for line in line_items(page, tp):
                if line["rect"].y0 > H * (0.35 if pno == 0 else 0.12):
                    continue
                text = clean_name_text(line["text"])
                if looks_like_name(text):
                    cands.append({"text": text, "page": pno, "rect": line["rect"],
                                  "size": line["rect"].height, "bold": False})
                elif looks_like_single_name(text) and line["rect"].y0 <= H * 0.22:
                    all_h = sorted(l["rect"].height for l in line_items(page, tp)) or [0]
                    others = [l["rect"].height for l in line_items(page, tp)
                              if l["rect"].y0 <= H * 0.35 and l is not line]
                    cands.append({"text": text, "page": pno, "rect": line["rect"], "size": line["rect"].height,
                                  "bold": False, "single": True, "median": all_h[len(all_h) // 2],
                                  "others_max": max(others, default=0)})
            continue
        merged_lines = line_items(page)
        raw_words = page_raw_words(page)
        ls_rows = []                       # rows that were letter-spaced in the PDF ("D r . M a s o o d")
        for ml in merged_lines:
            raw_n = sum(1 for w in raw_words if ml["rect"].contains(fitz.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)))
            if raw_n >= 8 and raw_n >= 2 * len(ml["words"]):
                ls_rows.append(ml)
        data = page.get_text("dict")
        all_sizes = sorted(float(sp.get("size", 0)) for b in data.get("blocks", []) if b.get("type") == 0
                           for ln in b.get("lines", []) for sp in ln.get("spans", []) if sp.get("text", "").strip()) or [0]
        median_size = all_sizes[len(all_sizes) // 2]
        entries = []
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                spans = line.get("spans", [])
                text = clean_text(" ".join(sp.get("text", "") for sp in spans)).strip()
                bbox = fitz.Rect(line.get("bbox", (0, 0, 0, 0)))
                if not text or bbox.y0 > H * (0.35 if pno == 0 else 0.12):
                    continue
                centre = fitz.Point((bbox.x0 + bbox.x1) / 2, (bbox.y0 + bbox.y1) / 2)
                if any(r_["rect"].contains(centre) for r_ in ls_rows):
                    continue                       # re-added below from the re-joined words
                size = max((float(sp.get("size", 0)) for sp in spans), default=0)
                bold = any("bold" in str(sp.get("font", "")).lower() or (sp.get("flags", 0) & 16) for sp in spans)
                entries.append({"text": text, "rect": bbox, "size": size, "bold": bool(bold)})
        for r_ in ls_rows:
            if r_["rect"].y0 <= H * (0.35 if pno == 0 else 0.12):
                entries.append({"text": re.sub(r"(?<=[a-z])(?=[A-Z])", " ", r_["text"]),   # "MasoodAhmed" -> "Masood Ahmed"
                                "rect": fitz.Rect(r_["rect"]), "size": r_["rect"].height / 1.1, "bold": False})
        # Text pieces on the same visual row (rank / title / name / suffix often sit in
        # separate text blocks) are merged left-to-right before judging them.
        entries.sort(key=lambda e: (round(e["rect"].y0), e["rect"].x0))
        rows = []
        for e in entries:
            for row in rows:
                last = row[-1]
                overlap = min(last["rect"].y1, e["rect"].y1) - max(last["rect"].y0, e["rect"].y0)
                gap = e["rect"].x0 - last["rect"].x1
                big = max(last["rect"].height, e["rect"].height)
                same_size = min(last["size"], e["size"]) >= 0.6 * max(last["size"], e["size"], 0.1)
                if overlap > 0.6 * min(last["rect"].height, e["rect"].height) and -2 <= gap <= 1.5 * big and same_size:
                    row.append(e)
                    break
            else:
                rows.append([e])
        infos = []
        for row in rows:
            row.sort(key=lambda e: e["rect"].x0)
            rect = fitz.Rect(row[0]["rect"])
            for e in row[1:]:
                rect |= e["rect"]
            infos.append({"rect": rect, "text": clean_name_text(" ".join(e["text"] for e in row)),
                          "size": max(e["size"] for e in row), "bold": any(e["bold"] for e in row)})
        infos.sort(key=lambda i: (i["rect"].y0, i["rect"].x0))

        # A big name that wraps ("DR. DHIRENDRA SINGH" / "SOLANKI") arrives as two stacked rows of the
        # same size and alignment: join them when the combination reads as a name.
        merged = []
        pool = list(infos)
        while pool:
            cur = pool.pop(0)
            while True:
                found = None
                for j, nxt in enumerate(pool):
                    ratio = min(cur["size"], nxt["size"]) / max(cur["size"], nxt["size"], 0.1)
                    gap = nxt["rect"].y0 - cur["rect"].y1
                    h = max(cur["rect"].height, nxt["rect"].height)
                    same_col = (abs(cur["rect"].x0 - nxt["rect"].x0) <= 8 or
                                abs((cur["rect"].x0 + cur["rect"].x1) / 2 - (nxt["rect"].x0 + nxt["rect"].x1) / 2) <= 10)
                    if ratio >= 0.85 and -2 <= gap <= 0.7 * h and same_col and not _is_credential_line(nxt["text"]):
                        combined = clean_name_text(cur["text"] + " " + nxt["text"])
                        part_ok = any(looks_like_name(t) or looks_like_single_name(t) for t in (cur["text"], nxt["text"]))
                        if part_ok and looks_like_name(combined):
                            found = (j, combined)
                            break
                if not found:
                    break
                j, combined = found
                nxt = pool.pop(j)
                cur = {"rect": fitz.Rect(cur["rect"]) | nxt["rect"], "text": combined,
                       "size": max(cur["size"], nxt["size"]), "bold": cur["bold"] or nxt["bold"]}
            merged.append(cur)

        for info in merged:
            text, rect, size = info["text"], info["rect"], info["size"]
            if looks_like_name(text):
                cands.append({"text": text, "page": pno, "rect": rect, "size": size, "bold": info["bold"]})
            elif looks_like_single_name(text) and rect.y0 <= H * 0.22:
                others = [m["size"] for m in merged if m is not info]
                cands.append({"text": text, "page": pno, "rect": rect, "size": size, "bold": info["bold"],
                              "single": True, "median": median_size, "others_max": max(others, default=0)})
    return cands


def _rank_candidates(cands, doc, filename: str):
    file_hints = filename_name_hints(filename)
    emails = _email_local_hints(doc) if cands else []
    ranked = []
    for c in cands:
        page_h = doc[c["page"]].rect.height
        if c.get("single"):
            tok = re.sub(r"[^a-z]", "", c["text"].lower())
            prominent = c["size"] >= 1.35 * max(c.get("median", 0), 1)
            unique_largest = c["size"] >= 1.25 * max(c.get("others_max", 0), 1)
            confirmed = tok in file_hints or (len(tok) >= 4 and any(tok in e for e in emails))
            if not (prominent and (confirmed or unique_largest)):
                continue
        score = c["size"] * 10 + (12 if c["bold"] else 0)
        score += max(0.0, 30.0 * (1 - c["rect"].y0 / (page_h * 0.35)))
        toks = [re.sub(r"[^a-z]", "", t.lower()) for t in c["text"].split()]
        if any(h in toks for h in file_hints):
            score += 60
        if any(len(t) >= 4 and any(t in e for e in emails) for t in toks):
            score += 25
        if parse_title_and_name(c["text"])[0]:
            score += 10
        ranked.append((score, c))
    ranked.sort(key=lambda x: -x[0])
    return [c for _, c in ranked]








def page_width_guard(rect: fitz.Rect) -> float:
    return max(180.0, rect.width * 8)


def _same_row_value(lines: list[dict], label_rect: fitz.Rect):
    candidates = []
    for line in lines:
        r = line["rect"]
        vertical_overlap = min(r.y1, label_rect.y1) - max(r.y0, label_rect.y0)
        if vertical_overlap <= 0 or r.x0 <= label_rect.x1 + 2:
            continue
        if r.x0 > label_rect.x1 + page_width_guard(label_rect):
            continue
        candidates.append(line)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x["rect"].x0)
    c = candidates[0]
    return c["text"], c["rect"]


def _same_row_values(lines: list[dict], label_rect: fitz.Rect) -> list[tuple]:
    """Every text cell on the same visual row to the right of a label (all columns of a table row)."""
    out = []
    for line in lines:
        r = line["rect"]
        if min(r.y1, label_rect.y1) - max(r.y0, label_rect.y0) <= 0.4 * min(r.height, label_rect.height):
            continue
        if r.x0 <= label_rect.x1 + 2 or r.x0 > label_rect.x1 + page_width_guard(label_rect) * 2:
            continue
        out.append((line["text"], r))
    return out


_REG_CONTINUATION_RE = re.compile(r"(?i)council|\b[A-Z]{1,4}MC\b|\b(?:NMC|MCI|SMC)\b|\d{4,}|regist")


def find_labeled_value(lines: list[dict], label_re: re.Pattern):
    for idx, line in enumerate(lines):
        m = label_re.match(line["text"])
        if not m:
            continue
        inline = m.group(1).strip(" :,-–—")
        if inline:
            return inline, line["rect"]
        same = _same_row_value(lines, line["rect"])
        if same:
            return same
        if idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if 0 <= nxt["rect"].y0 - line["rect"].y1 < 30:
                return nxt["text"], nxt["rect"]
    return None


def _name_targets(candidate_name: str) -> list[tuple[str, int]]:
    """(compact_target, max_words) for every way the name can appear:
    "Dr. Masood Ahmed Tahashildar", "Masood Tahashildar", "Tahashildar M", "Tahashildar MA",
    "M. A. Tahashildar" (publication author lists)."""
    title, body = parse_title_and_name(candidate_name)
    out: list[tuple[str, int]] = []

    def add(tokens: list[str], extra: int = 0):
        compact = "".join(tokens)
        if compact and all(compact != c for c, _ in out):
            out.append((compact, len(tokens) + 1 + extra))

    for nm in (candidate_name, body):
        toks = re.sub(r"[^a-z0-9]+", " ", nm.lower()).strip().split()
        if toks:
            add(toks)
    toks = re.sub(r"[^a-z0-9]+", " ", body.lower()).strip().split()
    if len(toks) >= 2:
        first, last = toks[0], toks[-1]
        given = toks[:-1]
        inits_all = "".join(t[0] for t in given)
        for compact, words in (
            (first + last, 2), (last + first, 2),
            (last + inits_all, 1 + len(inits_all)), (last + first[0], 2),
            (inits_all + last, 1 + len(inits_all)), (first[0] + last, 2),
        ):
            if len(compact) >= 7 and all(compact != c for c, _ in out):   # short surnames are too ambiguous
                out.append((compact, words + 1))
    return out


def name_rects_in_line(page: fitz.Page, line: dict, candidate_name: str, fuzzy: bool = False) -> list[fitz.Rect]:
    words = line["words"]
    normalized = [re.sub(r"[^a-z0-9]+", "", w[4].lower()) for w in words]
    out = []
    for target_compact, max_words in _name_targets(candidate_name):
        for i in range(len(words)):
            compact = ""
            selected = []
            for j in range(i, min(len(words), i + max_words + 1)):
                if not normalized[j]:
                    continue
                compact += normalized[j]
                selected.append(words[j])
                matched = compact == target_compact
                if not matched and fuzzy and len(target_compact) >= 8 and len(compact) >= len(target_compact) * 0.8:
                    matched = difflib.SequenceMatcher(None, compact, target_compact).ratio() >= 0.86
                if matched:
                    out.append(padded_rect(page, fitz.Rect(
                        min(w[0] for w in selected), min(w[1] for w in selected),
                        max(w[2] for w in selected), max(w[3] for w in selected)), 2.5, 1.5))
                    break
                if len(compact) >= len(target_compact) * (1.25 if fuzzy else 1):
                    break
    return out


def detect_name(doc: fitz.Document, filename: str = "") -> tuple[str, int | None, fitz.Rect | None]:
    """Layered name detection that works for text PDFs, scans and mixed PDFs.

    1. Most prominent name-like line in the page header (font size / OCR height,
       cross-checked against file name and email address).
    2. Explicit "Name:" label anywhere (two-column tables included).
    3. A line with a title (Dr./Mr./...) near the top.
    4. Any name-like line (top 35%) that agrees with the file name.
    Returns ("", None, None) when nothing reliable is found; the caller then
    asks the user to type the name instead of failing silently.
    """
    cands = _rank_candidates(_name_candidates(doc), doc, filename)
    if cands:
        best = cands[0]
        return best["text"], best["page"], best["rect"]

    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        found = find_labeled_value(line_items(page, textpage), NAME_LABEL_RE)
        if found:
            value = clean_name_text(found[0])
            if 2 <= len(clean_words(value)) <= 6 and not any(ch.isdigit() for ch in value):
                return value, pno, found[1]

    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        for line in line_items(page, textpage):
            if line["rect"].y0 > page.rect.height * 0.30:
                continue
            title, words = parse_title_and_name(line["text"])
            if title and len(clean_words(words)) >= 2 and not BAD_NAME_RE.search(clean_name_text(line["text"])):
                return clean_name_text(line["text"]), pno, line["rect"]

    # A title with a single name, e.g. "DR. NIKITA" (large line at the top of the first pages).
    for pno, page in enumerate(doc):
        if pno >= 2:
            break
        textpage = get_ocr_textpage(page)
        for line in line_items(page, textpage):
            if line["rect"].y0 > page.rect.height * 0.45:
                continue
            title, words = parse_title_and_name(line["text"])
            ws = clean_words(words)
            if title in ("DR.", "PROF.") and len(ws) == 1 and looks_like_single_name(ws[0]):
                return clean_name_text(line["text"]), pno, line["rect"]

    hints = filename_name_hints(filename)
    if hints:
        for pno, page in enumerate(doc):
            textpage = get_ocr_textpage(page)
            for line in line_items(page, textpage):
                text = clean_name_text(line["text"])
                toks = [re.sub(r"[^a-z]", "", t.lower()) for t in text.split()]
                if looks_like_name(text) and any(h in toks for h in hints):
                    return text, pno, line["rect"]

    # Last resort: the biggest text in the header that reads as a name, even when it is glued to other words.
    for pno, page in enumerate(doc):
        if pno >= 2:
            break
        textpage = get_ocr_textpage(page)
        cands = prominent_name_windows(line_items(page, textpage), page.rect.height)
        if cands:
            return cands[0]["text"], pno, cands[0]["rect"]
    return "", None, None


def prominent_name_windows(lines: list[dict], page_height: float) -> list[dict]:
    """Structure-independent name finder (last resort).

    OCR/PDF generators sometimes glue the name to its neighbours ("MAHESH TIWARI © SURGICAL ...") or add
    stray symbols, so no single *line* reads as a name. Look at every run of 2-4 consecutive words inside the
    header, accept runs that read as a person's name, and rank them by how much taller the words are than the
    page's normal text (a CV's name is always its biggest text)."""
    heights = sorted((w[3] - w[1]) for l in lines for w in l["words"])
    if not heights:
        return []
    median = heights[len(heights) // 2] or 1.0
    found = []
    for line in lines:
        if line["rect"].y0 > page_height * 0.30:
            continue
        ws = sorted(line["words"], key=lambda w: w[0])
        toks = [re.sub(r"^[^A-Za-z]+|[^A-Za-z.]+$", "", w[4]) for w in ws]
        for i in range(len(ws)):
            for n in (4, 3, 2):
                if i + n > len(ws):
                    continue
                run = toks[i:i + n]
                if not all(re.fullmatch(r"[A-Za-z][A-Za-z.'’-]*", t or "") for t in run):
                    continue
                text = clean_name_text(" ".join(run))
                if not looks_like_name(text):
                    continue
                hs = sorted((w[3] - w[1]) for w in ws[i:i + n])
                h = hs[len(hs) // 2]
                if h < 1.2 * median:
                    continue
                rect = fitz.Rect(min(w[0] for w in ws[i:i + n]), min(w[1] for w in ws[i:i + n]),
                                 max(w[2] for w in ws[i:i + n]), max(w[3] for w in ws[i:i + n]))
                found.append({"text": text, "rect": rect, "size": h, "n": n})
                break                                   # longest valid run starting here
    found.sort(key=lambda c: (-round(c["size"]), c["rect"].y0, -c["n"]))
    return found


def detect_phone(doc: fitz.Document) -> tuple[str, int | None, fitz.Rect | None]:
    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        found = find_labeled_value(line_items(page, textpage), PHONE_LABEL_RE)
        if found and normalize_phone(found[0]):
            return found[0], pno, found[1]
    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        for line in line_items(page, textpage):
            for m in PHONE_RE.finditer(line["text"]):
                if _match_in_id_token(line["text"], m):
                    continue
                if normalize_phone(m.group(0)):
                    return m.group(0), pno, line["rect"]
    # OCR sometimes splits one number across several fragments ("76772 21268").
    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        if textpage is None:
            continue
        for text, rect in visual_row_matches(page, PHONE_RE, textpage):
            if normalize_phone(text):
                return text, pno, rect
    return "", None, None


def next_nonempty_lines(lines: list[dict], idx: int, max_lines=6):
    for j in range(idx+1, min(len(lines), idx+1+max_lines)):
        yield j, lines[j]


SECTION_HEADING_RE = re.compile(
    r"^\s*(?:career\s+objective|objective|profile|professional\s+(?:summary|profile|experience|details)|summary|"
    r"educat\w*|academic\w*|qualification\w*|scholastic|"
    r"experience|work\s+(?:experience|history)|employment|clinical\s+experience|"
    r"skills?|key\s+skills|core\s+competenc\w*|areas?\s+of\s+expertise|"
    r"projects?|publications?|research|certifications?|courses?|training|fellowships?|"
    r"awards?|honou?rs|achievements?|conferences?|presentations?|"
    r"references?|languages?|interests?|hobbies|declaration|"
    r"personal\s+(?:details|information|profile|data)|other\s+details|additional\s+information|"
    r"membership\w*|licen[cs]es?|internships?|posting\w*|appointments?|designation|present\s+designation)"
    r"\b", re.I,
)
_DEGREE_START_RE = re.compile(
    r"^\s*(?:m\.?\s?b\.?\s?b\.?\s?s|md|m\.d|ms|m\.s|mch|m\.ch|dm|d\.m|dnb|d\.n\.b|dgo|dch|bds|mds|bams|bhms|b\.?sc|m\.?sc|"
    r"b\.?tech|m\.?tech|mba|bba|phd|ph\.d|idccm|idcc|fccs|ficcm|diploma|fellowship|mrcp|mrcs|frcs|mnams)\b", re.I,
)
_INSTITUTION_WORD_RE = re.compile(
    r"(?i)\b(?:hospital|college|university|institute|institution|clinic|school|academy|centre|center|"
    r"company|ltd|pvt|limited|consultant|intensivist|surgeon|resident|professor|lecturer|physician|doctor|"
    r"department|dept|fellowship|qualification\w*|experience|years?|yrs?)\b"
)


def is_section_or_new_field(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    field_patterns = [
        NAME_LABEL_RE, PHONE_LABEL_RE, EMAIL_LABEL_RE,
        ADDRESS_LABEL_RE, REG_LABEL_RE, DOB_LABEL_RE, FAMILY_LABEL_RE, MARITAL_LABEL_RE,
    ]
    if any(p.match(t) for p in field_patterns):
        return True
    if SECTION_HEADING_RE.match(t):
        return True
    words = t.split()
    # Short "Something Like This:" lines and ALL-CAPS headings are section headings.
    if len(words) <= 6 and t.rstrip().endswith(":"):
        return True
    letters = re.sub(r"[^A-Za-z]", "", t)
    if letters and letters.isupper() and len(words) <= 5 and len(letters) >= 4:
        return True
    return False


_ADDRESS_NOT_RE = re.compile(
    r"(?i)\b(?:hospital|college|university|institute|institution|clinic|school|academy|centre|center|medical|"
    r"programme|program|residency|department|dept|rotation|training|camp|health|posting|posted|"
    r"experience|years?|yrs?|sessions?|survey|survey)\b"
)


def plausible_address_phrase(phrase: str) -> bool:
    """Keyword-triggered address guesses ("District ...", "Near ...", "Village ...") must contain a
    number or a known place name and must not look like an institution / job description."""
    if _ADDRESS_NOT_RE.search(phrase):
        return False
    if re.search(r"\d", phrase):
        return True
    toks = [re.sub(r"[^a-z]", "", w.lower()) for w in phrase.split()]
    return any(t in PLACE_WORDS for t in toks if t)


def _paren_balance(t: str) -> int:
    return t.count("(") - t.count(")")


def family_rects(page: fitz.Page, lines: list[dict]) -> list[fitz.Rect]:
    """Remove parents' / spouse details.

    "Father's Name: Dr X (MBBS, MD ... Ex HOD ... )" wraps over several lines, so a family label
    starts a *block* that continues while parentheses are open, the previous line ends in a
    continuation word/comma, or the next line starts in lower case - and stops at the next
    "Label:" / heading. "Marital status: Married, Spouse working as ..." keeps the status and
    loses the spouse clause."""
    out: list[fitz.Rect] = []
    used: set[int] = set()
    for idx, line in enumerate(lines):
        if idx in used:
            continue
        text = line["text"]
        is_family = bool(FAMILY_LABEL_RE.match(text))
        is_marital = bool(MARITAL_LABEL_RE.match(text))
        if not (is_family or is_marital):
            continue
        block = [line]
        bal = _paren_balance(text)
        for j in range(idx + 1, min(len(lines), idx + 6)):
            nxt = lines[j]
            prev = block[-1]
            gap = nxt["rect"].y0 - prev["rect"].y1
            if gap > 22 or nxt["rect"].y0 < prev["rect"].y0 - 2:
                break
            nt = nxt["text"]
            if is_section_or_new_field(nt) or FAMILY_LABEL_RE.match(nt) or MARITAL_LABEL_RE.match(nt) \
                    or _ANY_LABEL_RE.match(nt):
                break
            pt = prev["text"].rstrip()
            cont = (bal != 0 or re.search(r"[,&(/\-–—]$", pt) is not None
                    or re.search(r"(?i)\b(?:of|and|in|at|the|dept|deptt|department|hospital|with|as|a|an)$", pt) is not None
                    or nt[:1].islower())
            if not cont:
                break
            block.append(nxt)
            used.add(j)
            bal += _paren_balance(nt)
        used.add(idx)
        if is_family:
            for ln in block:
                out.append(padded_rect(page, ln["rect"], 3, 0.5))
        else:
            # keep "Marital status: Married," and remove everything from the spouse clause onward
            started = False
            for ln in block:
                ws = [w for w in ln["words"]]
                hit = None
                for k, w in enumerate(ws):
                    if SPOUSE_WORD_RE.match(w[4]):
                        hit = k
                        break
                if started or hit is not None:
                    sel = ws if started else ws[hit:]
                    started = True
                    if sel:
                        out.append(padded_rect(page, fitz.Rect(min(w[0] for w in sel), min(w[1] for w in sel),
                                                              max(w[2] for w in sel), max(w[3] for w in sel)), 2, 0.5))
    # "Dr. X S/o Y", "D/o Dr. Y" written inline anywhere
    for r in rects_for_regex_lines(page, RELATION_INLINE_RE, None):
        out.append(r)
    return out


def looks_like_address_continuation(text: str, prev_text: str = "") -> bool:
    """Is `text` plausibly the next line of a multi-line postal address?
    Qualification, experience and other CV content must never be swallowed."""
    t = text.strip()
    if not t or _hard_stop_line(t) or _DEGREE_START_RE.match(t) or _INSTITUTION_WORD_RE.search(t):
        return False
    if any(re.sub(r"[^a-z]", "", w.lower()) in DEGREE_TOKENS for w in t.split()):
        return False
    low = t.lower()
    if re.search(r"\d", t):                                              # plot / pincode / phone-like digits
        return True
    if re.search(r"\b(?:road|rd|street|st|lane|nagar|colony|sector|block|phase|apartments?|apt|society|"
                 r"vihar|enclave|marg|chowk|bazaar|market|park|extension|ext|village|district|dist|tehsil|"
                 r"post|near|opp|opposite|behind|house|flat|plot|floor|tower|residency|heights|city)\b", low):
        return True
    toks = [re.sub(r"[^a-z]", "", w.lower()) for w in t.split()]
    if any(tok in PLACE_WORDS for tok in toks if tok):
        return True
    if is_section_or_new_field(t):                                       # ALL-CAPS / "Something:" headings
        return False
    if prev_text.rstrip().endswith(",") and len(t.split()) <= 6:           # address line wrapped after a comma
        return True
    return False


def _hard_stop_line(t: str) -> bool:
    """A real field label or section heading (never part of an address, even if written in CAPITALS)."""
    return bool(any(p.match(t) for p in (NAME_LABEL_RE, PHONE_LABEL_RE, EMAIL_LABEL_RE, ADDRESS_LABEL_RE, REG_LABEL_RE,
                                          DOB_LABEL_RE, FAMILY_LABEL_RE, MARITAL_LABEL_RE))
                or SECTION_HEADING_RE.match(t))


def label_chain_rect(page: fitz.Page, line: dict, px: float = 3, py: float = 2) -> fitz.Rect:
    """Rect of a label line *without* the other column of a 2-column CV that happens to share its row:
    words are followed left-to-right until a wide gap ("PHONE:" ... [big gap] ... "MS Obstetrics (2020)")."""
    ws = sorted(line["words"], key=lambda w: w[0])
    chain = [ws[0]]
    for prev, w in zip(ws, ws[1:]):
        h = max(prev[3] - prev[1], w[3] - w[1], 1.0)
        if w[0] - prev[2] > 3.5 * h:
            break
        chain.append(w)
    r = fitz.Rect(min(w[0] for w in chain), min(w[1] for w in chain), max(w[2] for w in chain), max(w[3] for w in chain))
    return padded_rect(page, r, px, py)


def other_column_text(line: dict) -> tuple[str, fitz.Rect] | None:
    """The part of a label line that label_chain_rect() left out (text after the wide gap), if any."""
    ws = sorted(line["words"], key=lambda w: w[0])
    for i, (prev, w) in enumerate(zip(ws, ws[1:]), start=1):
        h = max(prev[3] - prev[1], w[3] - w[1], 1.0)
        if w[0] - prev[2] > 3.5 * h:
            rest = ws[i:]
            return (" ".join(x[4] for x in rest),
                    fitz.Rect(min(x[0] for x in rest), min(x[1] for x in rest), max(x[2] for x in rest), max(x[3] for x in rest)))
    return None


PIN_RE = re.compile(r"(?<![\d\-/.])[1-9]\d{5}(?![\d\-/.])")


def address_block_rects(page: fitz.Page, lines: list[dict]) -> list[fitz.Rect]:
    """Unlabeled postal address in the header ("210, S.F.S. Flats, / Rajouri Apartments, / ... / New Delhi 110064",
    often a right-aligned stack). The PIN code line anchors it; the lines stacked directly above it that share
    its alignment belong to the same address. A PIN code next to a place name elsewhere is removed on its own."""
    out = []
    limit = page.rect.height * 0.40
    for idx, line in enumerate(lines):
        m = PIN_RE.search(line["text"])
        if not m:
            continue
        toks = [re.sub(r"[^a-z]", "", w[4].lower()) for w in line["words"]]
        has_place = any(t in PLACE_WORDS for t in toks if t) or re.search(r"(?i)\b(?:pin|pincode|post)\b", line["text"])
        if not has_place and not (len(line["words"]) <= 3):
            continue                                        # a bare 6-digit number inside prose is not a PIN
        r0 = line["rect"]
        if page.number == 0 and r0.y0 <= limit:
            block = [line]
            cur = line
            for _ in range(7):
                # Nearest line directly above in the SAME column (list order is useless in 2-column CVs).
                best = None
                for prev in lines:
                    pr = prev["rect"]
                    if prev is cur or prev in block:
                        continue
                    gap = cur["rect"].y0 - pr.y1
                    lh = max(cur["rect"].height, pr.height, 6.0)
                    if gap > 1.6 * lh or gap < -2:
                        continue
                    aligned = (abs(pr.x1 - cur["rect"].x1) <= 14 or abs(pr.x0 - cur["rect"].x0) <= 14
                               or abs((pr.x0 + pr.x1) / 2 - (cur["rect"].x0 + cur["rect"].x1) / 2) <= 14)
                    if not aligned:
                        continue
                    if best is None or pr.y1 > best["rect"].y1:
                        best = prev
                if best is None:
                    break
                prev = best
                if (_is_credential_line(prev["text"]) or SECTION_HEADING_RE.match(prev["text"])
                        or NAME_LABEL_RE.match(prev["text"]) or EMAIL_RE.search(prev["text"])
                        or PHONE_LABEL_RE.match(prev["text"]) or len(prev["words"]) > 9
                        or re.search(r"(?i)\b(?:details|contact|skills|profile)\b", prev["text"])):
                    break
                block.append(prev)
                cur = prev
            for b in block:
                if b is line and len(line["words"]) > 5:
                    out.extend(_pin_run_rects(page, line))       # "JOB TITLE | CITY, PIN, INDIA | phone": keep the title
                else:
                    out.append(padded_rect(page, b["rect"], 3, 1.5))
        else:
            out.extend(_pin_run_rects(page, line))                # PIN (+ place words around it) anywhere else
    return out


def _pin_run_rects(page: fitz.Page, line: dict) -> list[fitz.Rect]:
    """Only the "City, 221005, India" run of a line (place words before and after the PIN code)."""
    ws = line["words"]
    is_place = lambda t: re.sub(r"[^a-z]", "", t.lower()) in PLACE_WORDS or t.strip() in {"-", "–", ",", "—", "@"}
    out = []
    for i, w in enumerate(ws):
        if not PIN_RE.search(w[4]):
            continue
        a, b = i, i
        while a > 0 and is_place(ws[a - 1][4]):
            a -= 1
        while b + 1 < len(ws) and is_place(ws[b + 1][4]):
            b += 1
        out.append(padded_rect(page, fitz.Rect(ws[a][0], ws[a][1], ws[b][2], ws[b][3]), 2, 1.5))
    return out


def dob_values(lines: list[dict]) -> list[str]:
    """The literal date strings labelled as date of birth (used to wipe the same date elsewhere, e.g. in the
    declaration "Date: 27 March 1998")."""
    vals = []
    for idx, line in enumerate(lines):
        if not DOB_LABEL_RE.match(line["text"]):
            continue
        found = find_labeled_value(lines, DOB_LABEL_RE)
        inline = DOB_LABEL_RE.match(line["text"]).group(1).strip(" :,-–—")
        cand = inline
        if not cand:
            same = _same_row_value(lines, line["rect"])
            if same:
                cand = same[0]
            elif idx + 1 < len(lines) and 0 <= lines[idx + 1]["rect"].y0 - line["rect"].y1 < 30:
                cand = lines[idx + 1]["text"]
        cand = cand.strip(" :,-–—")
        if re.search(r"\d{2,4}", cand) and len(cand) <= 30 and re.search(r"\d", cand):
            vals.append(cand)
    return vals


def contact_stack_rects(page: fitz.Page, lines: list[dict]) -> list[fitz.Rect]:
    """Header contact block read by POSITION, for text the OCR cannot read (a small e-mail wrapped over two lines
    came out as "dalaiaatleacii aaa"). Anchor = a line that is clearly a phone number or e-mail in the top part of
    the first page; the short, left-aligned lines stacked directly above/below it (address, e-mail, wrapped tail)
    are the same contact block and are removed with it."""
    if page.number != 0:
        return []
    H = page.rect.height
    top = [l for l in lines if l["rect"].y0 <= H * 0.40]
    anchors = []
    for l in top:
        t = l["text"]
        if len(l["words"]) > 6:
            continue                       # "JOB TITLE | CITY | phone" lines are handled value by value, title stays
        if EMAIL_RE.search(t) or (PHONE_RE.search(t) and normalize_phone(t)) or PHONE_LABEL_RE.match(t) or EMAIL_LABEL_RE.match(t):
            anchors.append(l)
    out = []
    seen = set()
    for a in anchors:
        for direction in (1, -1):
            cur = a
            for _ in range(3):
                best = None
                for c in top:
                    if c is cur or id(c) in seen:
                        continue
                    cr, rr = c["rect"], cur["rect"]
                    gap = (cr.y0 - rr.y1) if direction == 1 else (rr.y0 - cr.y1)
                    if gap < -1 or gap > 1.5 * max(rr.height, cr.height, 7.0):
                        continue
                    if abs(cr.x0 - a["rect"].x0) > 20 and abs(cr.x0 - cur["rect"].x0) > 20:
                        continue                                   # not the same column
                    if best is None or abs(gap) < abs(best[0]):
                        best = (gap, c)
                if best is None:
                    break
                c = best[1]
                t = c["text"].strip()
                if (len(c["words"]) > 7 or SECTION_HEADING_RE.match(t) or _hard_stop_line(t) and not (
                        PHONE_LABEL_RE.match(t) or EMAIL_LABEL_RE.match(t) or ADDRESS_LABEL_RE.match(t))
                        or _is_credential_line(t) or _DEGREE_START_RE.match(t)):
                    break
                seen.add(id(c))
                out.append(padded_rect(page, c["rect"], 3, 1.5))
                cur = c
        out.append(padded_rect(page, a["rect"], 3, 1.5))
    return out


def _clip_to_neighbors(r: fitz.Rect, words: list) -> fitz.Rect:
    """PDF redaction deletes every glyph whose box touches the rectangle, so a rect
    that overlaps the line above/below by a point would also delete that line.
    Pull the rect back from words that sit on a *different* row."""
    r = fitz.Rect(r)
    h = max(r.height, 1.0)
    for w in words:
        wr = fitz.Rect(w[:4])
        if not wr.intersects(r):
            continue
        cy = (wr.y0 + wr.y1) / 2
        if r.y0 <= cy <= r.y1 and wr.height >= 0.45 * h:
            continue                                    # same row, same text size: meant to be covered
        mid = (r.y0 + r.y1) / 2
        if cy > mid:                                    # neighbour below
            r.y1 = min(r.y1, max(r.y0 + 0.55 * h, wr.y0))
        else:                                           # neighbour above
            r.y0 = max(r.y0, min(wr.y1, r.y1 - 0.55 * h))
    return r


def redact_rects(page: fitz.Page, rects: list[fitz.Rect], logs: list[str], label: str):
    # Deduplicate overlapping rectangles, then apply real PDF redactions.
    unique = []
    for r in sorted(rects, key=lambda r: -r.get_area()):   # biggest first, so a wide rect is never dropped for a smaller one
        if r.get_area() <= 0:
            continue
        def overlap_ratio(a, b):
            inter = a & b
            if inter.is_empty:
                return 0.0
            return inter.get_area() / max(1.0, min(a.get_area(), b.get_area()))
        if not any(overlap_ratio(r, u) > 0.95 for u in unique):
            unique.append(r)
    words = page_raw_words(page)
    if words:
        unique = [_clip_to_neighbors(r, words) for r in unique]
    for r in unique:
        page.add_redact_annot(r, fill=(1, 1, 1), cross_out=False)
        logs.append(str(tuple(round(v, 2) for v in r)))
    return len(unique)


def extend_to_row(page: fitz.Page, rect: fitz.Rect, textpage=None) -> fitz.Rect:
    """Grow a name-line rect to the words immediately left/right of it on the
    same visual row (rank prefix "COL", suffix "(RETD.)" ...). Stops at a wide
    gap so a second column is never swallowed. Trailing degrees ("MBBS, MS, MCh")
    are *not* part of the name and stay visible."""
    words = page_words(page, textpage)
    h = max(rect.height, 6.0)
    # Same visual row = word centre inside the name line AND comparable text height,
    # so a smaller subtitle line right under a big name ("SENIOR RESIDENT") is never swallowed.
    row = [w for w in words
           if rect.y0 - 1 <= (w[1] + w[3]) / 2 <= rect.y1 + 1
           and (w[3] - w[1]) >= 0.45 * min(rect.height, max(w[3] - w[1], 1) * 3)
           and (w[3] - w[1]) >= 0.45 * rect.height]
    row.sort(key=lambda w: w[0])
    out = fitz.Rect(rect)
    changed = True
    while changed:
        changed = False
        for w in row:
            if w[0] < out.x0 and out.x0 - w[2] <= 2.0 * h:
                out.x0 = w[0]; changed = True
            elif w[2] > out.x1 and w[0] - out.x1 <= 2.0 * h:
                out.x1 = w[2]; changed = True
    chain = [w for w in row if w[0] >= out.x0 - 1 and w[2] <= out.x1 + 1]
    while len(chain) > 2 and (re.sub(r"[^a-z]", "", chain[-1][4].lower()) in (DEGREE_TOKENS | NAME_TAIL_NOISE | {""})
                              or chain[-1][4].strip("|").isdigit()):
        chain.pop()                      # degrees and "Curriculum Vitae  Page | 1" stay visible
    if chain:
        out = fitz.Rect(min(w[0] for w in chain), min(w[1] for w in chain),
                        max(w[2] for w in chain), max(w[3] for w in chain))
    return out


def redact_sensitive_content(
    doc: fitz.Document,
    original_name: str,
    name_page: int | None,
    original_phone: str,
    name_line_rect: fitz.Rect | None = None,
):
    logs = {
        "name_rects": [], "address_rects": [], "phone_rects": [],
        "email_rects": [], "registration_rects": [], "dob_rects": [],
        "social_rects": [], "photo_rects": [], "family_rects": [],
        "pages": doc.page_count,
        "ocr_pages": [],
    }

    # Exact candidate name is private wherever it appears, not only in header.
    name_variants = {original_name, original_name.replace(" ", "  ")}
    title, body_name = parse_title_and_name(original_name)
    if title:
        name_variants.add(body_name)
        name_variants.add(f"{title} {body_name}")
    phone_digits = normalize_phone(original_phone)
    dob_texts: list[str] = []
    for _pg in doc:                                   # the same birth date may be repeated ("Date: 27 March 1998")
        try:
            dob_texts.extend(dob_values(line_items(_pg, get_ocr_textpage(_pg))))
        except DetectionError:
            raise
        except Exception:
            logger.exception("dob pre-pass failed")
    dob_texts = list(dict.fromkeys(dob_texts))
    refs_started = False                    # once "References" has begun, everything after it belongs to other people

    for pno, page in enumerate(doc):
        textpage = get_ocr_textpage(page)
        if textpage is not None:
            logs["ocr_pages"].append(pno + 1)
        lines = line_items(page, textpage)
        rects = []
        ref_y = 0.0 if refs_started else float("inf")
        for ln_ in lines:
            if re.match(r"(?i)^\s*(?:references?|referees?)\b", ln_["text"]):
                ref_y = min(ref_y, ln_["rect"].y0)
                refs_started = True

        # 1) Candidate name is a document-wide privacy key. Remove every
        # occurrence, including headers, footers, signatures and personal tables.
        for line in lines:
            for r in name_rects_in_line(page, line, original_name, fuzzy=textpage is not None):
                rects.append(("name", r))
        for variant in name_variants:
            for r in rects_for_text(page, variant, textpage):
                rects.append(("name", r))
        for idx, line in enumerate(lines):
            if NAME_LABEL_RE.match(line["text"]):
                rects.append(("name", label_chain_rect(page, line)))
                same = _same_row_value(lines, line["rect"])
                if same:
                    rects.append(("name", padded_rect(page, same[1], 3, 2)))
                elif idx+1 < len(lines) and lines[idx+1]["rect"].y0-line["rect"].y1 < 30:
                    rects.append(("name", padded_rect(page, lines[idx+1]["rect"], 3, 2)))

        # 1b) The detected name line itself (e.g. "COL (DR.) NAME (RETD.)"): rank,
        # brackets and suffixes around the name must disappear with it.
        if name_line_rect is not None and name_page == pno:
            rects.append(("name", padded_rect(page, extend_to_row(page, fitz.Rect(name_line_rect), textpage), 3, 0.5)))

        # 2) Addresses: detect EVERY labeled address block, including
        # "Address No 1", "Address No 2", etc. Continue until another field
        # or a new section. This fixes multi-line address failures.
        for idx, line in enumerate(lines):
            if not ADDRESS_LABEL_RE.match(line["text"]):
                continue
            rects.append(("address", label_chain_rect(page, line)))
            # Capture the value on same line and genuine address continuation lines only.
            base_y = line["rect"].y1
            prev_text = line["text"]
            got_more = False
            label_x0 = line["rect"].x0
            for j, nxt in next_nonempty_lines(lines, idx, max_lines=6):
                gap = nxt["rect"].y0 - base_y
                if gap > 34:
                    break
                if nxt["rect"].x0 > label_x0 + 120:
                    continue                    # the other column of a 2-column CV
                if not looks_like_address_continuation(nxt["text"], prev_text):
                    break
                rects.append(("address", padded_rect(page, nxt["rect"], 3, 2)))
                base_y = nxt["rect"].y1
                prev_text = nxt["text"]
                got_more = True
            if not got_more:
                oc = other_column_text(line)       # table layout: "Address |  12 Main Road, Delhi"
                if oc and looks_like_address_continuation(oc[0], ""):
                    rects.append(("address", padded_rect(page, oc[1], 3, 2)))

        # 2a-0) Signature block: "Declaration ... / <Name> / <City, State>" -> remove the place line.
        for idx, line in enumerate(lines):
            if not re.match(r"(?i)^\s*(?:declaration|i\s+hereby\s+declare)", line["text"]):
                continue
            base_y = line["rect"].y1
            for nxt in lines[idx + 1: idx + 7]:
                if nxt["rect"].y0 - base_y > 70:
                    break
                toks = [re.sub(r"[^a-z]", "", w[4].lower()) for w in nxt["words"]]
                toks = [t for t in toks if t]
                if toks and len(toks) <= 5 and all(t in PLACE_WORDS for t in toks):
                    rects.append(("address", padded_rect(page, nxt["rect"], 3, 2)))
                base_y = max(base_y, nxt["rect"].y1)

        # 2a) Place/location lines at the end of CVs are also personal location data.
        for line in lines:
            if PLACE_LABEL_RE.match(line["text"]) or LOCATION_LABEL_RE.match(line["text"]):
                rects.append(("address", label_chain_rect(page, line)))
                same = _same_row_value(lines, line["rect"])
                if same:
                    rects.append(("address", padded_rect(page, same[1], 3, 2)))

        # 2b) Address-like fragments that occur without an "Address:" label.
        # We remove the address phrase, not the whole line, so professional
        # text such as "Kendriya Vidyalaya" can remain visible.
        for line in lines:
            if line["rect"].y0 >= ref_y:
                continue                    # organisation addresses of referees are not the candidate's
            for m in ADDRESS_HEURISTIC_RE.finditer(line["text"]):
                phrase = m.group(0).strip()
                # Require a meaningful location signal; don't redact generic
                # words such as "road" in an unrelated sentence by themselves.
                low = phrase.lower()
                signals = sum(k in low for k in (
                    "road", "street", "lane", "nagar", "colony", "sector",
                    "district", "distt", "pin", "pincode", "post", "village",
                    "house", "flat", "plot", "near", "tehsil"
                ))
                if signals < 1 or len(phrase) < 5 or not plausible_address_phrase(phrase):
                    continue
                for r in search_rects(page, phrase, textpage):
                    rects.append(("address", padded_rect(page, r, 2, 1.5)))

        # 3) Phone: every labeled phone and every phone-looking value on every page.
        for line in lines:
            if PHONE_LABEL_RE.match(line["text"]):
                rects.append(("phone", label_chain_rect(page, line)))
        for r in rects_for_regex_lines(page, PHONE_RE, textpage):
            # Only accept valid normalized numbers, avoiding dates/years.
            # Determine text covered approximately from its PDF rect.
            covered = " ".join(
                w[4] for w in (clean_words_list(textpage.extractWORDS()) if textpage is not None else page_raw_words(page))
                if fitz.Rect(r).intersects(fitz.Rect(w[:4]))
            )
            if len(normalize_phone(covered)) == 10:
                rects.append(("phone", r))

        # 4) Email: all occurrences, including footer/signature.
        for r in rects_for_regex_lines(page, EMAIL_RE, textpage):
            rects.append(("email", r))
        if textpage is not None:
            for r in rects_for_visual_rows_compact(page, EMAIL_RE, textpage):
                rects.append(("email", r))
        for line in lines:
            if EMAIL_LABEL_RE.match(line["text"]):
                rects.append(("email", label_chain_rect(page, line)))

        # 4a) Parents / spouse details (the personal-profile block).
        for r in family_rects(page, lines):
            rects.append(("family", r))

        # 4b) Social / messaging profile links (linkedin, github, wa.me ...).
        for r in rects_for_regex_lines(page, SOCIAL_RE, textpage):
            rects.append(("social", r))

        # 4b-2) Unlabeled postal address block (anchored on its PIN code) and stray PIN codes.
        for r in address_block_rects(page, lines):
            rects.append(("address", r))

        # 4b-3) Contact block by position (catches an e-mail the OCR garbled or wrapped over two lines).
        for r in contact_stack_rects(page, lines):
            rects.append(("email", r))

        # 4c) Unlabeled city/state in the header contact block.
        for r in (contact_location_rects(page, lines) if pno == 0 else []):
            rects.append(("address", r))

        # 5) Medical/professional/state registration: all occurrences/pages.
        for idx, line in enumerate(lines):
            if REG_LABEL_RE.match(line["text"]):
                rects.append(("registration", label_chain_rect(page, line)))
                # Table layout "Medical Council Registration | MP 29443": value sits in its own cell/line.
                # Only when the value is not already inside the label cell ("Registration No 141931"), and only
                # cells that look like a registration value - never the neighbouring "University" / "Year" cells.
                if not re.search(r"\d{3,}", line["text"]):
                    for same in _same_row_values(lines, line["rect"]):
                        if _REG_CONTINUATION_RE.search(same[0]) or re.search(r"[A-Za-z]{0,4}[\s./-]*\d{3,}", same[0]):
                            rects.append(("registration", padded_rect(page, same[1], 3, 2)))
                # "Registration:" heading followed by "• Delhi Medical Council (DMC)- 85778" lines.
                base_y = line["rect"].y1
                for j, nxt in next_nonempty_lines(lines, idx, max_lines=3):
                    if nxt["rect"].y0 - base_y > 30 or not _REG_CONTINUATION_RE.search(nxt["text"]) \
                            or is_section_or_new_field(nxt["text"]):
                        break
                    rects.append(("registration", padded_rect(page, nxt["rect"], 3, 2)))
                    base_y = nxt["rect"].y1
        for r in rects_for_regex_lines(page, REG_INLINE_RE, textpage):
            rects.append(("registration", r))
        # Council / registration / government-ID formats (wording-independent).
        for pattern in REG_EXTRA_RES:
            for r in rects_for_regex_lines(page, pattern, textpage):
                rects.append(("registration", r))
            if textpage is not None:
                for r in rects_for_visual_rows_compact(page, pattern, textpage):
                    rects.append(("registration", r))
        # "Regd. No." at the end of a line, number on the next line.
        for idx, line in enumerate(lines[:-1]):
            nxt = lines[idx + 1]
            if REG_LABEL_ONLY_RE.search(line["text"]) and REG_VALUE_ONLY_RE.match(nxt["text"]) \
                    and 0 <= nxt["rect"].y0 - line["rect"].y1 < 30:
                rects.append(("registration", padded_rect(page, line["rect"], 3, 2)))
                rects.append(("registration", padded_rect(page, nxt["rect"], 3, 2)))

        # 6) DOB: personal data, including two-column personal-detail tables.
        for idx, line in enumerate(lines):
            if DOB_LABEL_RE.match(line["text"]):
                rects.append(("dob", label_chain_rect(page, line)))
                same = _same_row_value(lines, line["rect"])
                if same:
                    rects.append(("dob", padded_rect(page, same[1], 3, 2)))
                elif idx + 1 < len(lines) and 0 <= lines[idx+1]["rect"].y0 - line["rect"].y1 < 30 \
                        and not is_section_or_new_field(lines[idx+1]["text"]) \
                        and not _DEGREE_START_RE.match(lines[idx+1]["text"]) \
                        and re.search(r"\d", lines[idx+1]["text"]):
                    rects.append(("dob", padded_rect(page, lines[idx+1]["rect"], 3, 2)))
        for r in rects_for_regex_lines(page, DOB_RE, textpage):
            rects.append(("dob", r))
        for txt in dob_texts:                         # same date repeated in the declaration / signature block
            for r in rects_for_text(page, txt, textpage):
                rects.append(("dob", r))

        # Tidy: header separators (| • ·) left dangling next to a removed value.
        if rects:
            all_words = clean_words_list(textpage.extractWORDS()) if textpage is not None else page_raw_words(page)
            for w in all_words:
                if w[4] not in ("|", "•", "·", "||") or w[1] > page.rect.height * 0.30:
                    continue
                wr = fitz.Rect(w[:4])
                for _, r in list(rects):
                    same_row = min(wr.y1, r.y1) - max(wr.y0, r.y0) > 0.5 * wr.height
                    near = 0 <= wr.x0 - r.x1 <= 8 or 0 <= r.x0 - wr.x1 <= 8
                    if same_row and near:
                        rects.append(("address", padded_rect(page, wr, 1.5, 1.5)))
                        break

        by_label = {}
        for label, r in rects:
            by_label.setdefault(label, []).append(r)

        redact_rects(page, by_label.get("name", []), logs["name_rects"], "name")
        redact_rects(page, by_label.get("address", []), logs["address_rects"], "address")
        redact_rects(page, by_label.get("phone", []), logs["phone_rects"], "phone")
        redact_rects(page, by_label.get("email", []), logs["email_rects"], "email")
        redact_rects(page, by_label.get("social", []), logs["social_rects"], "social")
        redact_rects(page, by_label.get("family", []), logs["family_rects"], "family")
        redact_rects(page, by_label.get("registration", []), logs["registration_rects"], "registration")
        redact_rects(page, by_label.get("dob", []), logs["dob_rects"], "dob")

        # IMPORTANT: apply after all annotations for this page.
        page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_PIXELS if textpage is not None else fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        )
        if textpage is not None:
            # Belt and braces for scans: also paint an opaque white box over every removed spot, so the page
            # looks clean even if a pixel redaction did not blank one of the areas.
            for _label, r in rects:
                try:
                    page.draw_rect(fitz.Rect(r), color=None, fill=(1, 1, 1), width=0, overlay=True)
                except Exception:
                    logger.exception("could not draw cover box")

    return logs


def _as_rect(x) -> fitz.Rect:
    if isinstance(x, str):
        nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", x)[:4]]
        return fitz.Rect(*nums)
    return fitz.Rect(x)


def _name_confirmed(doc, original_name: str, filename: str) -> bool:
    toks = [re.sub(r"[^a-z]", "", t.lower()) for t in original_name.split()]
    toks = [t for t in toks if len(t) >= 4 and t not in ("doctor",)]
    hay = " ".join(_email_local_hints(doc)) + " " + " ".join(filename_name_hints(filename))
    return any(t in hay for t in toks)


def blind_name_band(doc: fitz.Document, logs: dict, original_name: str = "", name_page=None, name_rect=None,
                    filename: str = "") -> bool:
    """Last safety net for scans whose big name heading OCR cannot read at all: the name sits directly above the
    contact block (address / phone / e-mail). Cover that band so the name never stays visible."""
    page = doc[0]
    if get_ocr_textpage(page) is None:
        return False
    H, W = page.rect.height, page.rect.width
    contact = []
    for key in ("address_rects", "phone_rects", "email_rects"):
        for x in logs.get(key, []):
            try:
                r = _as_rect(x)
            except Exception:
                continue
            if r.y0 < H * 0.45 and not r.is_empty:
                contact.append(r)
    if not contact:
        return False
    top = min(r.y0 for r in contact)
    if logs["name_rects"]:
        # A name was removed somewhere. Only add the band when that "name" cannot be the heading above the contact
        # block (e.g. the address line "Marthandam, India" was mistaken for the name) and nothing confirms it.
        located_above = name_page == 0 and name_rect is not None and name_rect.y1 <= top + 2
        if located_above or name_rect is None or _name_confirmed(doc, original_name, filename):
            return False
    left = min(r.x0 for r in contact)
    right = max(r.x1 for r in contact)
    band = fitz.Rect(max(left - 14, 0), max(top - 44, H * 0.04), min(W * 0.93, right + 130), top - 2)
    if band.height < 8:
        return False
    redact_rects(page, [band], logs["name_rects"], "name")
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)
    page.draw_rect(band, color=None, fill=(1, 1, 1), width=0, overlay=True)
    logger.warning("name heading not readable by OCR - covered by position: %s", band)
    return True


def plan_candidate_photos(doc: fitz.Document) -> dict:
    """Find photos on the untouched pages. Detection must happen *before* any redaction:
    re-encoding an image after other redactions can push a borderline face below the
    detector's threshold."""
    plan = {}
    for pno, page in enumerate(doc):
        if pno >= 2:  # candidate photos live on the first pages
            break
        rects = photo.detect_photo_rects(page)
        if rects:
            plan[pno] = rects
    return plan


def redact_candidate_photos(doc: fitz.Document, logs: dict, plan: dict | None = None):
    """Remove the candidate's photo from every kind of CV.

    Detection is pixel based (see photo.py): it works for embedded images,
    scans and photos baked into a full-page image. Redaction removes the
    *pixels* (PDF_REDACT_IMAGE_PIXELS), so the photo cannot be recovered from
    the PDF, and the vector frame around it is removed too. Text is untouched.
    """
    logs["photo_detector"] = photo.detector_name()
    line_art = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", fitz.PDF_REDACT_LINE_ART_NONE)
    text_none = getattr(fitz, "PDF_REDACT_TEXT_NONE", fitz.PDF_REDACT_TEXT_REMOVE)
    if plan is None:
        plan = plan_candidate_photos(doc)
    for pno, rects in plan.items():
        page = doc[pno]
        for r in rects:
            pad = fitz.Rect(r.x0 - 3, r.y0 - 3, r.x1 + 3, r.y1 + 3) & page.rect
            if pad.is_empty:
                continue
            page.add_redact_annot(pad, fill=(1, 1, 1), cross_out=False)
            logs["photo_rects"].append(f"p{pno + 1}:" + str(tuple(round(v, 1) for v in pad)))
        page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_PIXELS,
            graphics=line_art,
            text=text_none,
        )


def _band_is_busy(page: fitz.Page, rect: fitz.Rect) -> bool:
    """True when the band already contains visible content (text/graphics)."""
    try:
        pix = page.get_pixmap(clip=rect & page.rect, dpi=40, colorspace=fitz.csGRAY, alpha=False)
        samples = pix.samples
        dark = sum(1 for b in samples if b < 200)
        return dark / max(len(samples), 1) > 0.004
    except Exception:
        return False


LOGO_WATERMARK_PATH = os.path.join(os.path.dirname(__file__), "assets", "logo_watermark.png")


def add_watermark_and_code(doc: fitz.Document, cv_code: str, watermark_text: str = WATERMARK, add_logo: bool = True):
    logo_xref = 0
    for page in doc:
        # Everything scales with page size so scanned/A3/phone-size pages look
        # exactly as professional as a normal A4 CV.
        k = max(0.8, min(3.2, page.rect.width / 595.0))
        header = fitz.Rect(24 * k, 12 * k, page.rect.width - 24 * k, 36 * k)
        page.insert_textbox(
            header, f"CV Code: {cv_code}", fontsize=10 * k, fontname="hebo",
            color=(0.22, 0.22, 0.22), align=fitz.TEXT_ALIGN_LEFT, overlay=True
        )
        footer = fitz.Rect(18 * k, page.rect.height - 34 * k, page.rect.width - 18 * k, page.rect.height - 12 * k)
        # Footer copy only when the bottom margin is free, so it never prints
        # on top of CV content (the header code is always present).
        if not _band_is_busy(page, footer):
            page.insert_textbox(
                footer, f"CV Code: {cv_code}", fontsize=9 * k, fontname="helv",
                color=(0.35, 0.35, 0.35), align=fitz.TEXT_ALIGN_CENTER, overlay=True
            )
        point = fitz.Point(page.rect.width / 2 - 150 * k, page.rect.height / 2 + 110 * k)
        rot = fitz.Matrix(1, 1).prerotate(40)
        page.insert_text(
            point, watermark_text, fontsize=26 * k, fontname="helv",
            color=(0.65, 0.65, 0.65), fill_opacity=0.32,
            stroke_opacity=0, morph=(fitz.Point(page.rect.width / 2, page.rect.height / 2), rot), overlay=True
        )
        if add_logo and os.path.exists(LOGO_WATERMARK_PATH):
            # Faded logo in the middle of the page (opacity is baked into the picture). The same picture object is
            # reused on every page, so the file stays small.
            try:
                side = min(page.rect.width * 0.46, page.rect.height * 0.40)
                c = fitz.Point(page.rect.width / 2, page.rect.height / 2)
                box = fitz.Rect(c.x - side / 2, c.y - side / 2, c.x + side / 2, c.y + side / 2)
                if logo_xref:
                    page.insert_image(box, xref=logo_xref, keep_proportion=True, overlay=True)
                else:
                    logo_xref = page.insert_image(box, filename=LOGO_WATERMARK_PATH, keep_proportion=True, overlay=True)
            except Exception as exc:                    # the logo is decoration - never fail a CV because of it
                logger.warning("could not add logo watermark: %s", exc)


def redact_signatures(doc: fitz.Document, logs: dict):
    """Blank handwritten signatures (pasted images, scans, drawn scribbles near a signature
    anchor) at pixel level, and remove typed "Sd/-" marks. Surrounding text is never touched."""
    logs["signature_rects"] = []
    line_art = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", fitz.PDF_REDACT_LINE_ART_NONE)
    text_none = getattr(fitz, "PDF_REDACT_TEXT_NONE", fitz.PDF_REDACT_TEXT_REMOVE)
    for pno, page in enumerate(doc):
        tp = get_ocr_textpage(page)
        lines = line_items(page, tp)
        words = [fitz.Rect(w[:4]) for w in page_words(page, tp)]
        ink, typed = signature.detect_signature_rects(page, lines, words)
        if not ink and not typed:
            continue
        raw_words = page_raw_words(page)
        for r in ink:
            pad = _clip_to_neighbors(fitz.Rect(r.x0 - 3, r.y0 - 3, r.x1 + 3, r.y1 + 3) & page.rect, raw_words) if raw_words else \
                (fitz.Rect(r.x0 - 3, r.y0 - 3, r.x1 + 3, r.y1 + 3) & page.rect)
            if pad.is_empty:
                continue
            page.add_redact_annot(pad, fill=(1, 1, 1), cross_out=False)
            logs["signature_rects"].append(f"p{pno + 1}:" + str(tuple(round(v, 1) for v in pad)))
        if ink:
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, graphics=line_art, text=text_none)
        for r in typed:
            page.add_redact_annot(fitz.Rect(r) & page.rect, fill=(1, 1, 1), cross_out=False)
            logs["signature_rects"].append(f"p{pno + 1}:typed")
        if typed:
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE)


def sanitize_document(doc: fitz.Document):
    """Strip identity hidden outside the visible page: document metadata (author,
    title often contains the candidate name), XMP, bookmarks, attachments,
    mailto/tel/social links and form fields."""
    try:
        doc.set_metadata({})
    except Exception:
        pass
    try:
        doc.del_xml_metadata()
    except Exception:
        pass
    try:
        doc.set_toc([])
    except Exception:
        pass
    try:
        for name in list(doc.embfile_names()):
            doc.embfile_del(name)
    except Exception:
        pass
    risky = re.compile(r"(?i)^(?:mailto:|tel:|sms:|https?://(?:www\.)?(?:wa\.me|api\.whatsapp\.com|linkedin\.com|github\.com|facebook\.com|instagram\.com|twitter\.com|x\.com|t\.me))")
    for page in doc:
        for link in page.get_links():
            uri = link.get("uri") or ""
            if link.get("kind") == fitz.LINK_URI and risky.match(uri):
                try:
                    page.delete_link(link)
                except Exception:
                    pass
        try:
            for widget in list(page.widgets() or []):
                page.delete_widget(widget)
        except Exception:
            pass


def safe_filename(cv_code: str, suffix: str = "Space_Consultant") -> str:
    safe = re.sub(r"[^A-Za-z0-9]+", "_", cv_code).strip("_")
    return f"{safe}_{suffix}.pdf"


def _page_text(page: fitz.Page) -> str:
    tp = get_ocr_textpage(page)
    return clean_text(tp.extractText() if tp is not None else page.get_text())


def line_leaks(text: str, name_compact: str, phone: str) -> list[str]:
    """Reasons why one line of the *finished* CV still shows private data (pure function, easy to test)."""
    out = []
    compact = re.sub(r"[^a-z0-9]", "", text.lower())
    digits = re.sub(r"\D", "", text)
    if name_compact and len(name_compact) >= 5 and name_compact in compact:
        out.append("name")
    if phone and phone in digits:
        out.append("mobile")
    if EMAIL_RE.search(text) or re.search(r"[\w.+-]+\s*@\s*[\w-]+\s*\.\s*\w{2,}", text):
        out.append("email")
    if REG_INLINE_RE.search(text) or any(pat.search(text) for pat in REG_EXTRA_RES):
        out.append("registration")
    return out


def strict_line_sweep(doc: fitz.Document, original_name: str, original_phone: str) -> int:
    """Last resort: every line that still shows the name / mobile / e-mail / registration number is removed
    as a whole line (not just the matching words). Used only when two normal passes could not clean a CV."""
    title, body = parse_title_and_name(original_name)
    name_compact = re.sub(r"[^a-z0-9]", "", (body or original_name).lower())
    phone = normalize_phone(original_phone)
    removed = 0
    for page in doc:
        textpage = get_ocr_textpage(page)
        rects = []
        for line in line_items(page, textpage):
            if line_leaks(line["text"], name_compact, phone):
                rects.append(padded_rect(page, line["rect"], 3, 2))
        if rects:
            removed += redact_rects(page, rects, [], "strict")
            page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_PIXELS if textpage is not None else fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                text=fitz.PDF_REDACT_TEXT_REMOVE,
            )
    return removed


def verify_output(pdf_bytes: bytes, original_name: str, original_phone: str) -> list[str]:
    """Re-read the finished PDF (OCR for scanned pages) and confirm the name,
    mobile number and email addresses are really gone."""
    issues: list[str] = []
    title, body = parse_title_and_name(original_name)
    name_compact = re.sub(r"[^a-z0-9]", "", (body or original_name).lower())
    phone = normalize_phone(original_phone)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        for pno, page in enumerate(doc):
            try:
                text = _page_text(page)
            except DetectionError:
                issues.append(f"page {pno + 1}: could not be re-checked (OCR unavailable)")
                continue
            compact = re.sub(r"[^a-z0-9]", "", text.lower())
            digits = re.sub(r"\D", "", text)
            if name_compact and len(name_compact) >= 5 and name_compact in compact:
                issues.append(f"page {pno + 1}: name still readable")
            else:
                for tgt, _ in _name_targets(original_name)[2:]:
                    if len(tgt) >= 9 and tgt in compact:
                        issues.append(f"page {pno + 1}: name still readable")
                        break
            if phone and phone in digits:
                issues.append(f"page {pno + 1}: mobile number still readable")
            if EMAIL_RE.search(text) or re.search(r"[\w.+-]+\s*@\s*[\w-]+\s*\.\s*\w{2,}", text):
                issues.append(f"page {pno + 1}: email still readable")
            if any(REG_INLINE_RE.search(ln) or any(pat.search(ln) for pat in REG_EXTRA_RES) for ln in text.splitlines()):
                issues.append(f"page {pno + 1}: registration number still readable")
    finally:
        doc.close()
    return issues


def _save(doc: fitz.Document) -> bytes:
    out = io.BytesIO()
    doc.save(out, garbage=4, deflate=True, clean=True, encryption=fitz.PDF_ENCRYPT_NONE)
    return out.getvalue()


def process_pdf(
    data: bytes,
    original_filename: str = "input.pdf",
    name_override: str = "",
    phone_override: str = "",
    watermark: str = DEFAULT_WATERMARK,
    remove_photo: bool = True,
    add_logo: bool = True,
) -> ProcessResult:
    _started = time.monotonic()
    _OCR_STATE["slow"] = False
    _OCR_STATE["rescue"] = True
    _OCR_STATE["pic_used"] = 0.0
    wm = resolve_watermark(watermark)
    if not data[:1024].lstrip().startswith(b"%PDF"):
        raise DetectionError("NOT_A_PDF", "The uploaded file is not a valid PDF.")
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        raise DetectionError("NOT_A_PDF", "The uploaded PDF could not be opened (file may be damaged).")
    if doc.needs_pass:
        raise DetectionError("PASSWORD_PROTECTED", "This PDF is password protected. Please remove the password and upload again.")
    if doc.page_count == 0:
        raise DetectionError("EMPTY_PDF", "The uploaded PDF has no pages.")
    if doc.page_count > MAX_PAGES:
        raise DetectionError("TOO_MANY_PAGES", f"This PDF has {doc.page_count} pages; the limit is {MAX_PAGES}.")
    try:
        flatten_annotations(doc)
    except Exception:
        logger.exception("annotation flattening failed - continuing")

    try:
        name_guess, name_page, name_rect = ("", None, None)
        phone_guess, phone_page, _ = ("", None, None)
        if not name_override.strip():
            name_guess, name_page, name_rect = detect_name(doc, original_filename)
        if not phone_override.strip():
            phone_guess, phone_page, _ = detect_phone(doc)

        original_name = clean_name_text(name_override) if name_override.strip() else name_guess
        original_phone = phone_override.strip() or phone_guess

        missing = []
        if not original_name or len(clean_words(parse_title_and_name(original_name)[1])) < 1:
            missing.append("name")
        if not normalize_phone(original_phone):
            missing.append("mobile")
        if missing:
            hints = {}
            fh = filename_name_hints(original_filename)
            if fh:
                hints["name_guess"] = " ".join(t.capitalize() for t in fh[:3])
            if "name" in missing and "mobile" in missing:
                msg = "We could not detect the candidate name and mobile number automatically. Please enter them below."
            elif "name" in missing:
                msg = "We could not detect the candidate name automatically. Please enter it below."
            else:
                msg = "We could not detect the candidate mobile number automatically. Please enter it below."
            raise DetectionError("DETAILS_NOT_DETECTED", msg, missing=missing, hints=hints)

        cv_code = generate_cv_code(original_name, original_phone)
        logger.info("Name detected: %s | Mobile detected | CV Code: %s | pages=%s", bool(original_name), cv_code, doc.page_count)

        photo_plan = plan_candidate_photos(doc) if remove_photo else {}
        logs = redact_sensitive_content(doc, original_name, name_page, original_phone, name_rect)
        by_position = blind_name_band(doc, logs, original_name, name_page, name_rect, original_filename)
        if remove_photo:
            redact_candidate_photos(doc, logs, photo_plan)
        redact_signatures(doc, logs)
        sanitize_document(doc)
        add_watermark_and_code(doc, cv_code, wm["text"], add_logo)
        pdf_bytes = _save(doc)
        doc.close()
        _OCR_STATE["rescue"] = False             # the heading is covered now; later passes/checks need no re-read

        logger.info("pass 1 done after %.0fs", time.monotonic() - _started)
        issues = verify_output(pdf_bytes, original_name, original_phone)
        logger.info("verification done after %.0fs", time.monotonic() - _started)
        passes = 1
        if issues and time.monotonic() - _started > SOFT_DEADLINE_S:
            issues = list(issues) + ["time limit reached on this server - extra clean-up passes were skipped; please check the PDF"]
        elif issues:
            # Second, stricter pass on the already processed file.
            doc2 = fitz.open(stream=pdf_bytes, filetype="pdf")
            clear_ocr_cache(doc2)
            redact_sensitive_content(doc2, original_name, name_page, original_phone)
            pdf_bytes = _save(doc2)
            doc2.close()
            issues = verify_output(pdf_bytes, original_name, original_phone)
            passes = 2
            if issues and time.monotonic() - _started > SOFT_DEADLINE_S:
                issues = list(issues) + ["time limit reached on this server - the final clean-up pass was skipped; please check the PDF"]
            elif issues:
                doc3 = fitz.open(stream=pdf_bytes, filetype="pdf")
                clear_ocr_cache(doc3)
                strict_line_sweep(doc3, original_name, original_phone)
                pdf_bytes = _save(doc3)
                doc3.close()
                issues = verify_output(pdf_bytes, original_name, original_phone)
                passes = 3

        if by_position:
            issues = list(issues) + ["the name heading could not be read by OCR; the area above the contact details was covered - please glance at the top of page 1"]
        elif not logs["name_rects"]:
            # Typical for scans whose big heading the OCR cannot read: the name is still visible although the
            # post-check (which uses the same OCR) cannot see it. Do not pretend everything is fine.
            issues = list(issues) + ["the candidate name could not be located in the file - check the PDF and remove it manually"]
        report = {
            "pages": logs["pages"],
            "scanned_pages": logs["ocr_pages"],
            "name_removed": len(logs["name_rects"]),
            "phone_removed": len(logs["phone_rects"]),
            "email_removed": len(logs["email_rects"]),
            "address_removed": len(logs["address_rects"]),
            "registration_removed": len(logs["registration_rects"]),
            "dob_removed": len(logs["dob_rects"]),
            "links_removed": len(logs["social_rects"]),
            "photos_removed": len(logs["photo_rects"]),
            "photo_removal_requested": bool(remove_photo),
            "signatures_removed": len(logs.get("signature_rects", [])),
            "family_removed": len(logs.get("family_rects", [])),
            "photo_detector": logs.get("photo_detector", "none"),
            "watermark": wm["key"],
            "verified": not issues,
            "issues": issues,
            "passes": passes,
        }
        return ProcessResult(pdf_bytes, cv_code, safe_filename(cv_code, wm["suffix"]), logs, report)
    finally:
        try:
            if not doc.is_closed:
                doc.close()
        except Exception:
            pass
