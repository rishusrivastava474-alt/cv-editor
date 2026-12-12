# CV Privacy & Watermark — Fresh Project

A clean full-stack CV privacy processor built around FastAPI, PyMuPDF, React and Vite.

## Core behavior
- Generates CV Code BEFORE redaction.
- Exact code for `DR. ROHIT VAAMAN DWARAKANATH KAKKAR` + `+91-8185896109`: `DR. RVDK 6109`.
- Redacts candidate name, address, phone, email and registration/license IDs with blank PDF redactions.
- Uses a conservative top-of-page photo heuristic.
- Preserves professional content.
- Adds exact watermark `Space Consultant Ph.9891417909` to every page.
- Adds the same CV Code to every page.
- Fails clearly when name/mobile cannot be extracted; no CV00/CV0000 fallback.
- API: `GET /api/health`, `POST /api/process-cv`.

## Backend
```bash
cd backend
python -m venv .venv
# Windows
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

## Frontend
```bash
cd frontend
npm install
npm run dev
```
Set `VITE_API_URL=http://localhost:8000` for local development. For Netlify use `VITE_API_URL=https://cv-privacy-watermark-api.onrender.com`.

## Tests
```bash
cd backend
pytest -q
```


## V2 changes
- Watermark increased from 22 pt to 26 pt (2 pt above the requested 24 pt baseline) and made darker.
- CV Code is now shown in the top/header area of every page, while the existing footer copy remains.


## V3 privacy detection update

The privacy engine now scans **every page** rather than only the first page.

It removes:
- every occurrence of the detected candidate name
- every labeled address block, including Address No 1 / Address No 2 and multi-line continuation
- location/place lines such as `Place: ...`
- address-like fragments such as `... Road ...`, `... Nagar ...`, pin/district/post/village fields
- every phone/mobile/contact occurrence
- every email occurrence
- medical/professional/state registration identifiers, including inline forms
- explicitly labeled date of birth
- candidate photo when the image is a separate top-area portrait/square image

The detector uses PDF coordinates and real PDF redactions, so it does not merely hide the text with white font.

Scanned/image-only PDFs get an OCR fallback using PyMuPDF/Tesseract when available. OCR pages are redacted at the image-pixel level instead of only removing an invisible text layer.

CV code generation still happens **before redaction** and now also understands glued title forms such as `Dr.DALBIR SINGH`.

## V4 privacy matching update

The processor now treats the detected original candidate name as a document-wide privacy key.
It scans every page, including visual header/footer regions and personal-details tables, and removes every matching occurrence regardless of case. It also handles two-column `Label | Value` layouts for Name, Mobile, Email, Location and Date of Birth.

This specifically addresses CVs where the same candidate name appears in:
- the top header;
- a Personal Details table;
- a signature/references block;
- the repeating footer;
- another page.

The same all-page strategy is used for phone, email, location/address and registration identifiers.


## V5 — works for every CV, photo removal, reliable download

### Why scanned / unusual CVs failed before
Name detection only used OCR in one of its three steps, so image-only CVs without a literal `Name:` label ended with
*"candidate name was not detected anywhere in the CV"*. V5 detects the name in layers (header by font size/OCR height →
`Name:` label → title line → file-name/email cross-check), supports Title Case and ALL CAPS, and OCRs every scanned page once (cached).
If a CV still cannot be read, the API returns a structured `DETAILS_NOT_DETECTED` error and the UI shows a small form so the
recruiter can type the name/mobile and continue — it never dead-ends.

### Photo removal (all CV types)
`app/photo.py` renders the page and runs **MediaPipe face detection** (OpenCV Haar fallback), snaps the face to its photo frame or to
an embedded image, and removes the *pixels* (not just a white box). Full-page scans are never mistaken for a photo.

### Other privacy hardening
- Unlabeled city/state in the header contact block, LinkedIn/GitHub/WhatsApp links, mailto/tel link annotations.
- PDF metadata (author/title), XMP, bookmarks, attachments and form fields are stripped.
- Fuzzy matching of the candidate name on OCR pages.
- **Post-check:** the finished PDF is re-read (OCR for scans) to confirm name, mobile and email are gone; one automatic second pass if not.
- Watermark / CV Code scale with page size; the footer copy is skipped when the bottom margin is occupied (header code is always present).

### Download fix
The browser could not read `X-Output-Filename` / `X-CV-Code` because the API did not expose them through CORS, so the file had no name
and users printed to PDF instead. The API now sends `Access-Control-Expose-Headers` and `Content-Disposition`, and the UI downloads via a
Blob with a guaranteed filename (iOS uses the share sheet → *Save to Files*), plus Open / Copy code / preview.

### Deploy (important)
OCR needs Tesseract, which Render's plain Python runtime does not have. `render.yaml` and `backend/Dockerfile` deploy the API as a
Docker service with Tesseract installed. Check `GET /api/health` → `{"ocr": true, "photo_detector": "mediapipe"}`.
Use at least 1 GB RAM (MediaPipe + OCR). Set `ALLOWED_ORIGINS` to your Netlify URL in production.

### Tests
```bash
cd backend && pip install -r requirements-dev.txt && pytest -q
```


## V5.1 — upload PDF / Word / image, export PDF / Word / image
- **Upload:** PDF, Word (DOCX/DOC/ODT/RTF) or photos (JPG, PNG, WEBP, BMP, TIFF, GIF). Several photos = pages of one CV.
  Word is converted with LibreOffice, photos with Pillow (EXIF rotation respected); everything then goes through the same
  privacy pipeline as a PDF (OCR, face removal, verification).
- **Export:** `POST /api/export` turns the protected PDF into an **editable Word** file (pdf2docx; CV Code is written in the footer),
  or **PNG/JPG** (several pages → ZIP). Scanned CVs have no text to edit, so their Word file contains page pictures.
- `GET /api/health` now also reports `word_upload` and `word_export`.
- The Docker image now includes LibreOffice (+ fonts). Image is larger (~1 GB) and Word conversion takes ~5-15 s.
- Note: pdf2docx is GPL-3.0 licensed - fine for internal use; check the licence before redistributing the software.


## V5.2 — registration (DMC) + "works for every CV" fixes
- **Registration numbers, any style:** `DMC/R/02384`, `Delhi Medical Council (DMC)- 85778`, `DMC Reg. No. 12345`, `HMC-12345`, `MMC 2012/05/1234`,
  `NMC UID ...`, any state council abbreviation (`..MC`), and table rows like `Medical Council Registration | MP 29443`
  (value in its own cell/line). `Registration:` headings also remove the bullet lines under them. College + year (`CMC 2012`) is kept.
- **Name:** credentials after the name are ignored (`Dr. Name, MBBS, MD (General Medicine)`), and glued names (`Dr PoonamBhasne`) are split,
  so the CV Code initials (`DR. PB 4844`) and publication-author matches are right.
- **Phone:** the first valid number is the CV-Code number (`91-9911264844, 8800116012` -> 4844); digits inside an e-mail on the same line are ignored.
- **Address:** unlabeled header address blocks anchored on a PIN code (incl. right-aligned stacks) and stray PIN codes are removed.
- **Date of birth:** the same date repeated in the declaration (`Date: 27 March 1998`) is removed too.
- Tests: `backend/tests/test_registration_and_names.py`.
- **Invisible characters (U+200B zero-width space etc.)** from Google Docs/Word/Canva exports are stripped from every word before matching
  (this made `Dr PoonamBhasne` unreadable and produced the wrong CV Code `RA 4844`).
- **Scanned CV, name glued to other text / without "Dr.":** last-resort name finder takes the biggest 2-4 word run in the header that reads as a name
  (e.g. `MAHESH TIWARI`). Two-column CVs: address blocks are found by column position, rows are cut at column gaps so an e-mail/phone rect never wipes the neighbouring column.
- **Scanned CVs are OCR'd at two resolutions and merged** (set `OCR_EXTRA_PASSES=1` to turn the extra pass ON (off by default; needs >= 1 GB RAM)).
  If the candidate name cannot be located anywhere in the file, the result is no longer reported as `verified` (it lists the issue instead).
- **Photo option:** the page asks "Remove photo / Keep photo" (default: remove, remembered in the browser). API: `remove_photo=1|0` on `/api/process-cv`.
- **Fast start-up (fixes Render "Port scan timeout reached, no open ports detected"):** MediaPipe is loaded on the first photo detection and
  `/api/health` no longer imports pdf2docx, so the server opens its port within seconds. Free Render instances (512 MB) are still tight for
  MediaPipe + OCR + LibreOffice; if the deploy still times out, use a 2 GB instance or Hugging Face Spaces.
- **2-column / sidebar CVs (iOS, Canva, Word exports):** lines are cut at column gaps, an `ADDRESS:` label whose value is *below* it is no longer glued to
  the other column, and address words (`Apartments`, `Road`, `Nagar`, `School` ...) are never taken as the candidate name.
- **Contact block by position:** phone/e-mail lines in the header act as anchors; the short lines stacked above/below them (address, an e-mail the OCR could not read
  or that wrapped onto two lines) are removed with them. OCR is capped at `OCR_MAX_DPI=250` and Tesseract runs single-threaded (`OMP_THREAD_LIMIT=1`) to stay inside small instances.
- **No more crashes ("CORS blocked") on small instances:** the container's RAM limit is read at start. Below 1.5 GB the light OpenCV/Haar face detector is used instead of
  MediaPipe (override with `PHOTO_DETECTOR=mediapipe|haar`), OCR is capped at 200 dpi (`OCR_MAX_DPI`), and only one CV is processed at a time (`MAX_CONCURRENT_JOBS`, default 1).
  `/api/health` shows the active `photo_detector`.
- Each CV is now processed in a separate worker process (isolated.py): if a heavy scan runs out of memory or hangs, the server stays alive and returns a clear error (507 OUT_OF_MEMORY / 504 TOO_SLOW) instead of a restart that the browser shows as a CORS error.
- Slow servers: OCR resolution drops automatically when a page takes too long, extra clean-up passes are skipped after 110 s (reported in the issues list), job limit raised to 290 s, browser waits up to 330 s. Logs show 'OCR page N took Xs'.
- Scans: if OCR cannot read the big name heading, the top of page 1 is re-read separately (tesseract, 300 dpi, sparse mode) so the name is found and covered; lines like 'Dr … Government Medical College Attached Hospitals' are never taken as the candidate's name.
- Scans: header re-read is cheaper (one pass, top 38%) and runs only on the original; if the name heading still cannot be read, the band above the contact details is covered by position and the report says so.
- Scans: header re-read always runs on page 1; 'India', 'Attached Hospitals', 'Government …' etc. are never taken as a name; if the detected 'name' is not above the contact block and nothing confirms it, the band above the contact details is covered too.
- Photos: a 'face' found inside running text (detector false positive) is ignored, so sentences are never cut. Names: 'DR. NIKITA' (title + one word) is found; degree/specialty lines such as 'MBBS, MS (Obstetrics & Gynecology)' are never taken as a name.
- Highlight: after a CV is processed, "Highlight" opens an editor - tap a detected section (Education, Experience, ...) or drag boxes on any page (also scanned CVs), pick a colour, Apply. The highlighted PDF is what PDF/Word/PNG/JPG downloads are made from. New endpoints `/api/preview` and `/api/highlight` (backend/app/highlight.py).
- Word export: real diagonal Word watermark on every page, "CV Code" in every header, agency line in every footer, author/title properties cleared, any e-mail/phone scrubbed from the .docx. Scanned CVs become a Word file of page pictures (already stamped, so not stamped twice).
- PNG/JPG export: choose "Separate pages (ZIP)" or "One long image".
- White strip: in the highlight editor, drag a white strip over any word that was not removed; the words/pixels under it are erased (redaction), so they cannot be copied from the PDF or reappear in Word.
- Logo watermark: the Space Consultant logo (backend/app/assets/) is placed faded in the middle of every page of the PDF, and as a picture watermark in the Word export. Option 'Logo on watermark' (Add / Text watermark only) before processing.
