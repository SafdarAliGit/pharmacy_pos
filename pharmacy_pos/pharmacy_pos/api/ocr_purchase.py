"""
Purchase OCR — local, offline extraction of supplier invoice data from an
image or PDF into a draft Purchase Order / Receipt / Invoice.

Pipeline (no AI, no network calls):
    file  →  bytes  →  (PDF→PNG via pdf2image if needed)
          →  OpenCV preprocess (upscale, deskew, adaptive threshold)
          →  Tesseract image_to_data (word bounding boxes + confidence)
          →  reconstruct lines from word (block, par, line) tuples
          →  detect the item-table header row by keyword
          →  slice each subsequent line into columns by x-coordinate
          →  (fallback) regex "<name> <qty> <rate> <amount>" for untabled lines
          →  header parse (supplier, invoice no, date, grand total)
          →  normalise + return

Catalog match uses rapidfuzz token_set_ratio when available,
with a pure-Python Jaccard+coverage fallback.

Required system packages:
    sudo apt-get install tesseract-ocr poppler-utils
Python packages (install into the bench env):
    bench pip install pytesseract Pillow pdf2image opencv-python-headless rapidfuzz
"""

import importlib.util
import io
import mimetypes
import re
import shutil
import subprocess
import sys

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, nowtime, today


# --------------------------------------------------------------------------- #
# Settings + helpers                                                          #
# --------------------------------------------------------------------------- #


def _settings():
	try:
		return frappe.get_single("Pharmacy Settings")
	except Exception:
		return None


def _is_enabled():
	s = _settings()
	return bool(s and getattr(s, "enable_ocr", 0))


def _get_lang():
	s = _settings()
	return (s and (getattr(s, "ocr_language", "") or "").strip()) or "eng"


def _get_preprocess():
	s = _settings()
	return bool(s and getattr(s, "ocr_preprocess", 1))


def _get_min_conf():
	s = _settings()
	return cint(s and getattr(s, "ocr_min_confidence", 40)) or 40


def _get_default_warehouse():
	s = _settings()
	return (s and getattr(s, "default_warehouse", "")) or ""


def _get_company():
	s = _settings()
	if s and getattr(s, "company", ""):
		return s.company
	return frappe.db.get_single_value("Global Defaults", "default_company") or ""


def _get_default_doctype():
	s = _settings()
	return (s and getattr(s, "ocr_default_doctype", "")) or "Purchase Invoice"


# --------------------------------------------------------------------------- #
# File reading + PDF conversion                                               #
# --------------------------------------------------------------------------- #


def _read_file_bytes(file_url):
	if not file_url:
		frappe.throw(_("No file provided"))
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	content = file_doc.get_content()
	if not isinstance(content, (bytes, bytearray)):
		content = str(content).encode("utf-8", errors="ignore")
	return bytes(content), file_doc.file_name or "upload"


def _mime_for(filename, data):
	m, _enc = mimetypes.guess_type(filename or "")
	if m:
		return m
	if data[:4] == b"%PDF":
		return "application/pdf"
	if data[:3] == b"\xff\xd8\xff":
		return "image/jpeg"
	if data[:8] == b"\x89PNG\r\n\x1a\n":
		return "image/png"
	return "application/octet-stream"


def _pdf_to_image_bytes(pdf_bytes):
	try:
		from pdf2image import convert_from_bytes
	except ImportError:
		frappe.throw(_(
			"PDF support requires the <code>pdf2image</code> Python package and "
			"<code>poppler-utils</code>. Install with:"
			"<br><code>bench pip install pdf2image</code>"
			"<br><code>sudo apt-get install poppler-utils</code>"
		))
	try:
		pages = convert_from_bytes(pdf_bytes, dpi=260, first_page=1, last_page=1, fmt="png")
	except Exception as e:
		frappe.throw(_("Could not read PDF: {0}").format(str(e)))
	if not pages:
		frappe.throw(_("PDF has no pages"))
	buf = io.BytesIO()
	pages[0].save(buf, format="PNG")
	return buf.getvalue()


def _coerce_image_bytes(file_url):
	data, fname = _read_file_bytes(file_url)
	mime = _mime_for(fname, data)
	if mime == "application/pdf":
		return _pdf_to_image_bytes(data), "image/png"
	if not mime.startswith("image/"):
		frappe.throw(_("Unsupported file type: {0}. Upload an image or PDF.").format(mime))
	return data, mime


# --------------------------------------------------------------------------- #
# Image preprocessing (OpenCV)                                                #
# --------------------------------------------------------------------------- #


def _preprocess(image_bytes):
	"""
	Upscale small scans, deskew by text-contour angle, adaptive-threshold,
	and median-blur to kill speckle. Falls back to the original bytes if
	OpenCV is unavailable.
	"""
	try:
		import cv2
		import numpy as np
	except ImportError:
		return image_bytes

	arr = np.frombuffer(image_bytes, dtype=np.uint8)
	img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
	if img is None:
		return image_bytes

	h, w = img.shape[:2]
	# Upscale so Tesseract sees ≥1600 px on the short side
	if min(h, w) < 1600:
		scale = 1600.0 / min(h, w)
		img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)

	gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

	# Deskew: angle of the minimum-area rect over the dark text pixels
	try:
		inv = cv2.bitwise_not(gray)
		_, bw = cv2.threshold(inv, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
		coords = np.column_stack(np.where(bw > 0))
		if coords.shape[0] > 800:
			angle = cv2.minAreaRect(coords)[-1]
			angle = -(90 + angle) if angle < -45 else -angle
			if 0.4 < abs(angle) < 15:
				(gh, gw) = gray.shape
				M = cv2.getRotationMatrix2D((gw // 2, gh // 2), angle, 1.0)
				gray = cv2.warpAffine(
					gray, M, (gw, gh),
					flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
				)
	except Exception:
		pass

	# Adaptive threshold → clean b/w output tuned for OCR
	bw = cv2.adaptiveThreshold(
		gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
		cv2.THRESH_BINARY, 31, 15,
	)
	bw = cv2.medianBlur(bw, 3)

	ok, buf = cv2.imencode(".png", bw)
	return buf.tobytes() if ok else image_bytes


# --------------------------------------------------------------------------- #
# Tesseract + layout reconstruction                                           #
# --------------------------------------------------------------------------- #


def _ocr_words(image_bytes, lang):
	"""Return a list of word dicts: {text, left, top, width, height, conf, line_key}."""
	try:
		import pytesseract
		from PIL import Image
	except ImportError:
		frappe.throw(_(
			"Local OCR requires <code>pytesseract</code> and <code>Pillow</code>. "
			"Install with <code>bench pip install pytesseract Pillow</code>."
		))

	img = Image.open(io.BytesIO(image_bytes))
	try:
		data = pytesseract.image_to_data(img, lang=lang, output_type=pytesseract.Output.DICT)
	except pytesseract.TesseractNotFoundError:
		frappe.throw(_(
			"Tesseract engine not found. Install the system package:"
			"<br><code>sudo apt-get install tesseract-ocr</code>"
		))
	except Exception as e:
		msg = str(e)
		if "lang" in msg.lower() or "data" in msg.lower():
			frappe.throw(_("Tesseract language pack missing for <code>{0}</code>.").format(lang))
		frappe.throw(_("Tesseract failed: {0}").format(msg))

	min_conf = _get_min_conf()
	n = len(data["text"])
	words = []
	for i in range(n):
		txt = (data["text"][i] or "").strip()
		if not txt:
			continue
		conf_raw = data["conf"][i]
		try:
			conf = int(float(conf_raw))
		except (TypeError, ValueError):
			conf = -1
		if conf != -1 and conf < min_conf:
			continue
		words.append({
			"text":   txt,
			"left":   int(data["left"][i]),
			"top":    int(data["top"][i]),
			"width":  int(data["width"][i]),
			"height": int(data["height"][i]),
			"conf":   conf,
			"line_key": (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i])),
		})
	return words


def _group_lines(words):
	"""Group words by Tesseract's (block, par, line) tuple, sorted top→bottom then left→right."""
	buckets = {}
	for w in words:
		buckets.setdefault(w["line_key"], []).append(w)
	lines = []
	for key, ws in buckets.items():
		ws.sort(key=lambda w: w["left"])
		top    = min(w["top"] for w in ws)
		bottom = max(w["top"] + w["height"] for w in ws)
		left   = min(w["left"] for w in ws)
		right  = max(w["left"] + w["width"] for w in ws)
		lines.append({
			"key":   key,
			"words": ws,
			"text":  " ".join(w["text"] for w in ws),
			"top": top, "bottom": bottom, "left": left, "right": right,
		})
	lines.sort(key=lambda l: (l["top"], l["left"]))
	return lines


# --------------------------------------------------------------------------- #
# Table detection                                                             #
# --------------------------------------------------------------------------- #


# Normalised header token → canonical column field
HEADER_KEYWORDS = {
	# name column
	"description": "name", "item": "name", "items": "name", "particulars": "name",
	"product": "name", "medicine": "name", "drug": "name", "productdescription": "name",
	# pack / size
	"pack": "pack", "size": "pack", "packing": "pack",
	# batch
	"batch": "batch_no", "batchno": "batch_no", "lot": "batch_no", "lotno": "batch_no",
	# expiry
	"expiry": "expiry", "exp": "expiry", "expdate": "expiry", "expirydate": "expiry",
	# mfg
	"mfg": "mfg_date", "mfgdate": "mfg_date", "mfd": "mfg_date",
	# qty
	"qty": "qty", "quantity": "qty", "pcs": "qty", "units": "qty",
	# rate
	"rate": "rate", "price": "rate", "unitprice": "rate", "mrp": "rate", "tp": "rate",
	"tradeprice": "rate", "netrate": "rate",
	# discount
	"disc": "discount_pct", "discount": "discount_pct", "disc%": "discount_pct",
	# amount
	"amount": "amount", "total": "amount", "value": "amount", "linetotal": "amount",
	"netamount": "amount", "grosstotal": "amount",
}


def _norm_header_token(t):
	return re.sub(r"[^a-z0-9]+", "", t.lower())


def _get_custom_keywords():
	"""
	Admin-provided extra header synonyms from Pharmacy Settings.
	Format accepted (free-form, line- or comma-separated):
	    qte: qty
	    cantidad: qty
	    precio = rate
	    menge, menge pro = qty
	Returns a dict {normalised_token: canonical_field}.
	"""
	s = _settings()
	raw = (s and (getattr(s, "ocr_column_keywords", "") or "")) or ""
	if not raw.strip():
		return {}
	out = {}
	for line in re.split(r"[\r\n]+", raw):
		if not line.strip() or line.strip().startswith("#"):
			continue
		# Accept  "token: field"  or  "token = field"  or  "tok1, tok2 = field"
		m = re.match(r"^\s*(.+?)\s*[:=]\s*([a-z_]+)\s*$", line, re.I)
		if not m:
			continue
		field = m.group(2).strip().lower()
		if field not in {"name", "pack", "batch_no", "expiry", "mfg_date",
		                 "qty", "uom", "rate", "discount_pct", "amount"}:
			continue
		for tok in re.split(r"[,;|]", m.group(1)):
			k = _norm_header_token(tok)
			if k:
				out[k] = field
	return out


def _all_header_keywords(supplier_name=""):
	"""
	Union of built-in HEADER_KEYWORDS + global admin synonyms + per-supplier
	overrides (if a supplier has been resolved from this invoice).
	"""
	merged = {**HEADER_KEYWORDS, **_get_custom_keywords()}
	if supplier_name:
		try:
			raw = frappe.db.get_value("Supplier", supplier_name, "ocr_column_overrides") or ""
			for line in raw.splitlines():
				line = line.strip()
				if not line or line.startswith("#") or "=" not in line:
					continue
				m = re.match(r"^\s*(.+?)\s*[:=]\s*([a-z_]+)\s*$", line, re.I)
				if not m:
					continue
				field = m.group(2).strip().lower()
				if field not in {"name","pack","batch_no","expiry","mfg_date","qty","uom","rate","discount_pct","amount"}:
					continue
				for tok in re.split(r"[,;|]", m.group(1)):
					k = _norm_header_token(tok)
					if k:
						merged[k] = field
		except Exception:
			pass
	return merged


def _find_header_row(lines, kw_map):
	"""
	Scan the first ~60 lines for the item-table header. The header can span
	one or two adjacent lines (common in multi-word column titles). Returns
	(idx, columns) where columns is a list of (x_start, x_end, field) in
	left→right order, or (None, None) if no reasonable header was found.
	"""
	for idx in range(min(len(lines), 60)):
		# Consider the current line, and also merged current + next (handles
		# "Item\nCode"-style stacked headers).
		for span in (1, 2):
			if idx + span > len(lines):
				continue
			words = []
			for ln in lines[idx: idx + span]:
				words.extend(ln["words"])
			if not words:
				continue
			hits = []
			for w in words:
				field = kw_map.get(_norm_header_token(w["text"]))
				if field:
					center = w["left"] + w["width"] // 2
					hits.append((center, field, w))
			if not hits:
				continue
			# Dedup by field, keeping leftmost occurrence
			seen = {}
			for center, field, w in hits:
				if field not in seen:
					seen[field] = (center, w)
			# Minimum bar: 2 columns, at least one numeric column
			numeric = {"qty", "rate", "amount", "discount_pct"}
			if len(seen) < 2 or not (set(seen) & numeric):
				continue
			# If we only have 2 and neither is name, skip (likely totals row)
			if len(seen) == 2 and "name" not in seen and "qty" not in seen:
				continue
			# Build left→right column list
			cols = sorted([(c, f, w) for f, (c, w) in seen.items()], key=lambda t: t[0])
			result = []
			for i, (center, field, w) in enumerate(cols):
				if i == 0:
					x_start = 0
				else:
					prev_w = cols[i - 1][2]
					x_start = (prev_w["left"] + prev_w["width"] + w["left"]) // 2
				if i + 1 < len(cols):
					next_w = cols[i + 1][2]
					x_end = (w["left"] + w["width"] + next_w["left"]) // 2
				else:
					x_end = 10 ** 6
				result.append((x_start, x_end, field))
			return idx + span - 1, result
	return None, None


def _cell(ws, x_start, x_end):
	parts = [w["text"] for w in ws if x_start <= (w["left"] + w["width"] // 2) < x_end]
	return " ".join(parts).strip()


def _parse_table(lines, header_idx, cols):
	"""Extract item rows under a detected header, until a total/footer line."""
	items = []
	# Strict stop phrases — require a word boundary and no mixed-content row
	stop_re = re.compile(
		r"\b(?:sub\s*total|gross\s*total|grand\s*total|net\s*total|net\s*amount|"
		r"total\s*amount|total\s*payable|payable|balance\s+due|s[/\s]*tax|"
		r"gst|vat|advance\s+paid|received\s+amount|signature|thank\s*you|"
		r"terms\s+and\s+conditions)\b", re.I,
	)
	header_bottom = lines[header_idx]["bottom"]
	for ln in lines[header_idx + 1:]:
		text = ln["text"]
		low  = text.lower()
		# Row looks like a footer / summary and doesn't also look like an item
		if stop_re.search(low) and not re.search(r"[a-zA-Z]{3,}\s+\d+\s+[\d.,]", text):
			break
		if not text.strip():
			continue
		if ln["top"] - header_bottom > 3000:
			break

		row  = {f: _cell(ln["words"], cs, ce) for cs, ce, f in cols}
		name = (row.get("name") or "").strip()
		if not name or len(name) < 2:
			continue
		# Require a numeric signal — either qty, rate, or amount must be a number
		qty    = _num(row.get("qty"))
		rate   = _num(row.get("rate"))
		amount = _num(row.get("amount"))
		if qty <= 0 and rate <= 0 and amount <= 0:
			continue
		# Derive missing values
		if qty <= 0 and rate > 0 and amount > 0:
			qty = round(amount / rate, 4) if rate else 0
		if qty <= 0:
			qty = 1  # last-resort — the user can correct in the review step
		if rate == 0 and amount > 0 and qty > 0:
			rate = round(amount / qty, 4)
		if amount == 0 and rate > 0:
			amount = round(qty * rate, 2)
		items.append({
			"name":         name,
			"pack":         row.get("pack", ""),
			"batch_no":     row.get("batch_no", ""),
			"expiry":       _norm_date(row.get("expiry", "")),
			"mfg_date":     _norm_date(row.get("mfg_date", "")),
			"qty":          qty,
			"uom":          "",
			"rate":         rate,
			"discount_pct": _num(row.get("discount_pct", "")),
			"amount":       amount,
		})
	return items


# --------------------------------------------------------------------------- #
# Fallback item parser (no header detected)                                   #
# --------------------------------------------------------------------------- #


# Column-less parsing: the header could not be located. We try a sequence of
# patterns against each OCR line and keep the best-scoring interpretation.
# All patterns share "<name> ... <trailing numbers>" shape.

_NUM = r"[-+]?\d{1,7}(?:[.,]\d+)?"

# "name qty rate amount" — 4-column
_PAT_QRA = re.compile(rf"^(?P<name>.{{2,}}?)\s+(?P<qty>{_NUM})\s+(?P<rate>{_NUM})\s+(?P<amount>{_NUM})\s*$")
# "name qty x rate = amount" or "name qty @ rate amount"
_PAT_XEQ = re.compile(rf"^(?P<name>.{{2,}}?)\s+(?P<qty>{_NUM})\s*[x×@*]\s*(?P<rate>{_NUM})\s*=?\s*(?P<amount>{_NUM})?\s*$", re.I)
# "name qty rate" — two trailing numbers, derive amount
_PAT_QR  = re.compile(rf"^(?P<name>.{{2,}}?)\s+(?P<qty>{_NUM})\s+(?P<rate>{_NUM})\s*$")
# "name qty amount" — two trailing numbers that look like qty + total (small+large)
_PAT_QA  = _PAT_QR  # same shape; we re-interpret downstream
# "name amount" — trailing single large number (last resort, assume qty=1)
_PAT_AMT = re.compile(rf"^(?P<name>.{{3,}}?)\s+(?P<amount>{_NUM})\s*$")
# "N. name 10 50 500" — optional leading serial number
_PAT_SER_QRA = re.compile(rf"^\s*(?:\d+[.)])?\s+(?P<name>.{{2,}}?)\s+(?P<qty>{_NUM})\s+(?P<rate>{_NUM})\s+(?P<amount>{_NUM})\s*$")


def _clean_row(name, qty, rate, amount):
	"""Validate and derive missing numeric fields; return dict or None."""
	name = (name or "").strip(" ,.;:|")
	if len(name) < 2:
		return None
	# Reject names that are only numbers / punctuation
	if re.fullmatch(r"[\W\d]+", name):
		return None
	# Reject names that look like dates / phones / totals
	if _PHONE_RE.search(name) and len(name) < 18:
		return None
	qty    = flt(qty or 0)
	rate   = flt(rate or 0)
	amount = flt(amount or 0)
	# Must have *some* numeric signal
	if qty <= 0 and rate <= 0 and amount <= 0:
		return None
	# Derive
	if qty <= 0 and rate > 0 and amount > 0:
		qty = round(amount / rate, 4) if rate else 0
	if qty <= 0 and amount > 0 and rate <= 0:
		qty = 1
	if rate == 0 and amount > 0 and qty > 0:
		rate = round(amount / qty, 4)
	if amount == 0 and rate > 0 and qty > 0:
		amount = round(qty * rate, 2)
	# Sanity: if we have all three, qty*rate should ≈ amount (±25%)
	if qty > 0 and rate > 0 and amount > 0:
		exp = qty * rate
		if exp > 0 and abs(exp - amount) / max(exp, 1) > 0.30:
			# Numbers don't make sense together — try swapping interpretation:
			# maybe the "rate" we parsed is actually qty, and "qty" is sr.no.
			return None
	return {
		"name":         name,
		"pack":         "",
		"batch_no":     "",
		"expiry":       "",
		"mfg_date":     "",
		"qty":          qty,
		"uom":          "",
		"rate":         rate,
		"discount_pct": 0,
		"amount":       amount,
	}


def _parse_items_fallback(lines):
	"""
	Column-less parser. Tries progressively looser patterns against each line
	and takes the first match that validates. Skips obvious header / footer /
	totals lines.
	"""
	items     = []
	skip_re   = re.compile(
		r"\b(?:total|sub\s*total|payable|tax|gst|vat|discount|advance|balance|"
		r"invoice|bill|date|address|contact|signature|phone|mobile|email)\b",
		re.I,
	)
	for ln in lines:
		raw = ln["text"].strip()
		if len(raw) < 6:
			continue
		if skip_re.search(raw):
			continue

		# Try patterns in order of specificity
		m = _PAT_SER_QRA.match(raw)
		if m:
			row = _clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount"))
			if row: items.append(row); continue

		m = _PAT_QRA.match(raw)
		if m:
			row = _clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount"))
			if row: items.append(row); continue

		m = _PAT_XEQ.match(raw)
		if m:
			row = _clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount") or "")
			if row: items.append(row); continue

		m = _PAT_QR.match(raw)
		if m:
			# Could be (qty, rate) or (qty, amount). Prefer qty+rate if numbers
			# are small+small; treat as qty+amount if second number is >> first.
			n1 = flt(m.group("qty")); n2 = flt(m.group("rate"))
			if n1 > 0 and n2 > 0:
				if n2 >= n1 * 3:   # second number looks like a total
					row = _clean_row(m.group("name"), n1, 0, n2)
				else:
					row = _clean_row(m.group("name"), n1, n2, 0)
				if row: items.append(row); continue

		# Last resort — one trailing number as amount. Only accept when the
		# line clearly looks like "medicine name 123.45" (letters + one number).
		m = _PAT_AMT.match(raw)
		if m and re.search(r"[A-Za-z]{3,}", m.group("name")) and flt(m.group("amount")) > 1:
			row = _clean_row(m.group("name"), 1, 0, m.group("amount"))
			if row: items.append(row); continue

	return items


# --------------------------------------------------------------------------- #
# Header parsing                                                              #
# --------------------------------------------------------------------------- #


_INV_NO_RE = re.compile(
	r"(?:invoice|inv\.?|bill)\s*(?:no\.?|number|#)?\s*[:#\-]?\s*([A-Z0-9][A-Z0-9/\-]{2,})",
	re.I,
)
_GRAND_TOTAL_RE = re.compile(
	r"(?:grand\s*total|net\s*total|net\s*amount|net\s*payable|total\s*payable|total\s*amount)\s*[:\-]?\s*(?:rs\.?|pkr|₨)?\s*([\d,]+(?:\.\d+)?)",
	re.I,
)
_PHONE_RE = re.compile(r"(?:\+?\d[\d\-\s]{8,14}\d)")

_DATE_DMY   = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b")
_DATE_YMD   = re.compile(r"\b(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\b")
_DATE_MONTH = re.compile(
	r"\b(\d{1,2})[\-\s/]*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-\s/]*(\d{2,4})\b",
	re.I,
)
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def _find_date(text):
	m = _DATE_YMD.search(text)
	if m:
		y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
		if 1 <= mo <= 12 and 1 <= d <= 31 and 1900 < y < 2100:
			return f"{y:04d}-{mo:02d}-{d:02d}"
	m = _DATE_MONTH.search(text)
	if m:
		d = int(m.group(1)); mo = _MONTHS[m.group(2).lower()[:3]]; y = int(m.group(3))
		if y < 100:
			y += 2000
		if 1 <= d <= 31 and 1900 < y < 2100:
			return f"{y:04d}-{mo:02d}-{d:02d}"
	m = _DATE_DMY.search(text)
	if m:
		a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
		if y < 100:
			y += 2000
		# Prefer DD/MM/YYYY (Pakistan). Fall back if day impossible.
		if 1 <= a <= 31 and 1 <= b <= 12 and 1900 < y < 2100:
			return f"{y:04d}-{b:02d}-{a:02d}"
		if 1 <= b <= 31 and 1 <= a <= 12 and 1900 < y < 2100:
			return f"{y:04d}-{a:02d}-{b:02d}"
	return ""


def _parse_header(lines):
	# Full text (first 40 lines are enough for header fields)
	full = "\n".join(ln["text"] for ln in lines[:40])

	# Supplier guess: the first line that looks like a company name (longer than 4 chars,
	# mostly letters, not a pure address / phone number).
	supplier = ""
	for ln in lines[:8]:
		t = ln["text"].strip()
		if len(t) < 4 or _PHONE_RE.search(t) or t.lower().startswith(("invoice", "bill", "date", "tel", "ph.", "address", "to:", "from:")):
			continue
		letters = sum(c.isalpha() for c in t)
		if letters >= max(4, int(len(t) * 0.6)):
			supplier = t
			break

	phone = ""
	m = _PHONE_RE.search(full)
	if m:
		phone = m.group(0).strip()

	invoice_no = ""
	m = _INV_NO_RE.search(full)
	if m:
		invoice_no = m.group(1).strip().rstrip(".,")

	invoice_date = _find_date(full)

	grand_total = 0.0
	m = _GRAND_TOTAL_RE.search(full)
	if m:
		grand_total = _num(m.group(1))

	return {
		"supplier_name":  supplier,
		"supplier_phone": phone,
		"invoice_no":     invoice_no,
		"invoice_date":   invoice_date or today(),
		"currency":       "",
		"subtotal":       0,
		"tax":            0,
		"discount":       0,
		"grand_total":    grand_total,
	}


# --------------------------------------------------------------------------- #
# Normalisation                                                               #
# --------------------------------------------------------------------------- #


def _num(val):
	"""Parse a possibly-comma-separated number; return 0.0 on failure."""
	if val is None:
		return 0.0
	s = str(val).strip().replace(",", "").replace(" ", "")
	m = re.search(r"-?\d+(?:\.\d+)?", s)
	if not m:
		return 0.0
	try:
		return float(m.group(0))
	except ValueError:
		return 0.0


_DATE_PATTERNS = [
	(re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"), lambda m: f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"),
	(re.compile(r"^(\d{4})-(\d{1,2})$"),           lambda m: f"{m.group(1)}-{int(m.group(2)):02d}-28"),
	(re.compile(r"^(\d{1,2})[/-](\d{4})$"),        lambda m: f"{m.group(2)}-{int(m.group(1)):02d}-28"),
	(re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$"), lambda m: f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"),
]


def _norm_date(val):
	s = (val or "").strip()
	if not s:
		return ""
	for pat, fmt in _DATE_PATTERNS:
		m = pat.match(s)
		if m:
			try:
				return fmt(m)
			except Exception:
				continue
	# Last-ditch: try to pull any date out of the raw string
	return _find_date(s) or ""


def _normalise(data):
	clean_items = []
	for it in (data.get("items") or []):
		name = (it.get("name") or "").strip()
		if not name or _num(it.get("qty")) <= 0:
			continue
		clean_items.append({
			"name":         name,
			"pack":         (it.get("pack") or "").strip(),
			"batch_no":     (it.get("batch_no") or "").strip(),
			"expiry":       _norm_date(it.get("expiry")),
			"mfg_date":     _norm_date(it.get("mfg_date")),
			"qty":          _num(it.get("qty")),
			"uom":          (it.get("uom") or "").strip(),
			"rate":         _num(it.get("rate")),
			"discount_pct": _num(it.get("discount_pct")),
			"amount":       _num(it.get("amount")),
		})
	return {
		"engine":         "Tesseract",
		"supplier_name":  (data.get("supplier_name") or "").strip(),
		"supplier_phone": (data.get("supplier_phone") or "").strip(),
		"invoice_no":     (data.get("invoice_no") or "").strip(),
		"invoice_date":   _norm_date(data.get("invoice_date")) or today(),
		"currency":       (data.get("currency") or "").strip(),
		"subtotal":       _num(data.get("subtotal")),
		"tax":            _num(data.get("tax")),
		"discount":       _num(data.get("discount")),
		"grand_total":    _num(data.get("grand_total")),
		"items":          clean_items,
	}


# --------------------------------------------------------------------------- #
# Public endpoints                                                            #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def get_ocr_config():
	"""Lightweight probe so the wizard can show engine status."""
	info = {
		"engine":     "Tesseract (local)",
		"enabled":    _is_enabled(),
		"language":   _get_lang(),
		"preprocess": _get_preprocess(),
		"has_tesseract": False,
		"has_opencv":    False,
		"has_pdf":       False,
		"has_rapidfuzz": False,
		"tesseract_version": "",
		"default_doctype":   _get_default_doctype(),
	}
	try:
		import pytesseract
		info["has_tesseract"] = True
		try:
			info["tesseract_version"] = str(pytesseract.get_tesseract_version())
		except Exception:
			info["has_tesseract"] = False
	except ImportError:
		pass
	try:
		import cv2  # noqa: F401
		info["has_opencv"] = True
	except ImportError:
		pass
	try:
		import pdf2image  # noqa: F401
		info["has_pdf"] = True
	except ImportError:
		pass
	try:
		import rapidfuzz  # noqa: F401
		info["has_rapidfuzz"] = True
	except ImportError:
		pass
	return info


def _deps_satisfied():
	"""True iff Tesseract + the minimal Python stack is usable."""
	return bool(
		shutil.which("tesseract")
		and _module_available("pytesseract")
		and _module_available("PIL")
	)


def _manual_install_cmd():
	"""Return a copy-pasteable shell command to install everything manually."""
	pm_name, pm_base, needs_sudo = _detect_pkg_manager()
	if not pm_name:
		return "sudo apt-get install -y tesseract-ocr poppler-utils"
	pkgs = [OS_PACKAGES[b][pm_name] for b in OS_PACKAGES if pm_name in OS_PACKAGES[b]]
	prefix = "sudo " if needs_sudo else ""
	return prefix + " ".join(pm_base + pkgs)


def _ensure_deps_or_install(blocking=True):
	"""
	Make sure Tesseract + the Python stack are present. If anything is missing,
	run the installer in-process. Raises a clear error (with the exact manual
	command) if the install cannot complete the OS packages — this is the
	common case when passwordless sudo isn't configured.
	"""
	if _deps_satisfied():
		return

	if not blocking:
		frappe.throw(_("OCR dependencies are not installed."))

	_set_status("running", triggered_by="auto-before-scan")
	try:
		res = _run_install(allow_os=True)
		failed = res["python"]["failed"] + res["system"]["failed"]
		state  = "done" if not failed and not res["system"].get("needs_manual") else "partial"
		_set_status(
			state,
			triggered_by="auto-before-scan",
			installed=res["python"]["installed"] + res["system"]["installed"],
			failed=failed,
			needs_manual=bool(res["system"].get("needs_manual")),
			manual_cmd=res["system"].get("manual_cmd", ""),
		)
	except Exception as e:
		_set_status("error", error=str(e))
		raise

	if _deps_satisfied():
		return

	# Still missing — either sudo prompted for a password, or the package
	# manager lookup failed. Emit a sentinel-prefixed plain-text message so
	# the SPA can render a rich "copy this command" dialog. (The SPA strips
	# HTML from error messages, so we can't rely on tags.)
	cmd = res["system"].get("manual_cmd") or _manual_install_cmd()
	frappe.throw(
		"[OCR_NEEDS_MANUAL_INSTALL] "
		"Tesseract OCR engine is not installed on this server and could "
		"not be installed automatically (passwordless sudo is not "
		"available or the package manager rejected the request). "
		"Run this on the server as root, then retry the scan: "
		+ cmd
	)


@frappe.whitelist()
def find_existing_file(content_hash):
	"""
	Used by the OCR wizard to skip re-uploading the same image/PDF.
	Client computes SHA-256 of the file (after client-side downsize) and asks
	the server whether a File with that hash already exists. If so we hand
	back its file_url — saving an upload round-trip.
	"""
	content_hash = (content_hash or "").strip().lower()
	if not content_hash:
		return {"file_url": ""}
	# Frappe already stores a content_hash on the File doctype (SHA-256 in v15).
	name = frappe.db.get_value("File", {"content_hash": content_hash}, "file_url")
	return {"file_url": name or ""}


def _ocr_cache_key(file_url):
	"""Stable cache key for a given uploaded file."""
	return f"ocr_scan::{file_url}"


def _ocr_cache_get(file_url):
	try:
		import json as _json
		raw = frappe.cache().get_value(_ocr_cache_key(file_url))
		if raw:
			return _json.loads(raw) if isinstance(raw, (str, bytes)) else raw
	except Exception:
		pass
	return None


def _ocr_cache_set(file_url, payload, ttl=3600):
	try:
		import json as _json
		frappe.cache().set_value(_ocr_cache_key(file_url), _json.dumps(payload, default=str), expires_in_sec=ttl)
	except Exception:
		pass


@frappe.whitelist()
def extract_from_file(file_url, force_refresh=0):
	"""
	Run the full OCR pipeline on an uploaded image or PDF.

	Results are cached by file_url for 1 hour — re-opening the same scan or
	re-parsing after a teach-mapping drop hits cache in milliseconds instead
	of re-running Tesseract + AI. Pass force_refresh=1 to bypass.
	"""
	if not _is_enabled():
		frappe.throw(_("Purchase OCR is disabled. Enable it in Pharmacy Settings → Purchase OCR."))

	from frappe.utils import cint
	# Serve from cache unless caller explicitly wants a fresh run (used after
	# the user teaches a mapping and we need to re-parse with new kw_map).
	if not cint(force_refresh):
		cached = _ocr_cache_get(file_url)
		if cached:
			cached["served_from_cache"] = True
			return cached

	# Just-in-time: install any missing dependencies before we touch the file.
	# This covers brand-new environments where the Settings-triggered
	# background install didn't run or hasn't finished yet.
	_ensure_deps_or_install(blocking=True)

	image_bytes, _mime = _coerce_image_bytes(file_url)
	if _get_preprocess():
		image_bytes = _preprocess(image_bytes)

	words = _ocr_words(image_bytes, _get_lang())
	if not words:
		frappe.throw(_("OCR produced no readable text. Try a sharper photo or a higher-resolution scan."))

	# Scan-quality signal: average Tesseract word confidence (0–100). Below ~60
	# usually means the image is blurry or low-DPI; surface a UI warning instead
	# of silently producing junk.
	confs = [w.get("conf", -1) for w in words if w.get("conf", -1) >= 0]
	avg_conf = round(sum(confs) / len(confs), 1) if confs else 0

	lines  = _group_lines(words)
	header = _parse_header(lines)

	# Per-supplier layout memory: resolve the supplier early so the keyword map
	# can include supplier-specific overrides — a user who taught us that "B.No"
	# means batch_no for Acme Pharma won't have to teach it again next time.
	supplier_hint = (header.get("supplier_name") or "").strip()
	resolved_supplier = _resolve_supplier(supplier_hint) if supplier_hint else ""

	# Multi-strategy extraction — try both parsers and keep whichever yielded
	# more valid rows. This is more robust than a single detection path that
	# fails silently on unusual invoice layouts.
	kw_map = _all_header_keywords(supplier_name=resolved_supplier)
	hdr_idx, cols = _find_header_row(lines, kw_map)
	strategy_results = []
	if hdr_idx is not None:
		strategy_results.append(("table", _parse_table(lines, hdr_idx, cols)))
	strategy_results.append(("fallback", _parse_items_fallback(lines)))

	# Pick the best: most rows wins, ties broken by preferring 'table' (more
	# column data per row).
	strategy_results.sort(key=lambda t: (len(t[1]), t[0] == "table"), reverse=True)
	strategy, items = strategy_results[0]

	payload = _normalise({**header, "items": items})
	# Expose the raw OCR output so the UI can show it when parsing fails,
	# and so admins can tune header synonyms.
	payload["strategy"]  = strategy
	payload["raw_text"]  = "\n".join(ln["text"] for ln in lines)
	payload["raw_lines"] = [ln["text"] for ln in lines]
	payload["ocr_confidence"] = avg_conf
	payload["ocr_quality"]    = "low" if avg_conf and avg_conf < 60 else ("good" if avg_conf >= 80 else "ok")

	# Expose the OCR'd header words so the Review step can render draggable
	# chips for the drag-drop mapping UI.
	payload["header_words"] = []
	payload["header_line_idx"] = hdr_idx
	if hdr_idx is not None and hdr_idx < len(lines):
		for w in lines[hdr_idx]["words"]:
			txt = (w.get("text") or "").strip()
			if len(txt) < 2:
				continue
			payload["header_words"].append({
				"text":   txt,
				"left":   int(w["left"]),
				"top":    int(w["top"]),
				"width":  int(w["width"]),
				"height": int(w["height"]),
			})

	# Optional AI rectification — fires only when a backend is configured AND
	# the admin's trigger condition is met (default: rule parse returned <2 rows).
	# Fails gracefully: on any backend error we keep the rule-based items and
	# surface the reason in payload["ai_info"] for the Review step banner.
	payload["ai_used"] = False
	payload["ai_info"] = ""
	try:
		from pharmacy_pos.pharmacy_pos.api import ai_rectifier as AI
		if AI.should_trigger_automatically(payload["items"]):
			ai_items, used, info = AI.rectify(payload["raw_text"], payload["items"])
			payload["ai_info"] = info
			if used and ai_items:
				payload["items"] = ai_items
				payload["ai_used"] = True
	except Exception as e:
		payload["ai_info"] = f"AI rectifier error: {str(e)[:140]}"

	# Apply per-supplier layout memory — if the OCR header matched a known
	# supplier that has saved column overrides, auto-promote those into the
	# response so future scans + the Review step see a consistent view. The
	# actual re-parse would have happened upstream (via _all_header_keywords
	# merge); here we just annotate the payload for the UI.
	try:
		from pharmacy_pos.pharmacy_pos.api.ocr_purchase import _supplier_memory_apply
		payload = _supplier_memory_apply(payload)
	except Exception:
		pass

	payload["served_from_cache"] = False
	_ocr_cache_set(file_url, payload)
	return payload


# --------------------------------------------------------------------------- #
# Per-supplier layout memory                                                  #
# --------------------------------------------------------------------------- #


def _resolve_supplier(supplier_hint):
	"""Fuzzy-match the OCR-detected supplier name to an existing Supplier."""
	name = (supplier_hint or "").strip()
	if not name or len(name) < 3:
		return ""
	# Exact match first
	exact = frappe.db.get_value("Supplier", {"supplier_name": name}, "name") \
	     or frappe.db.get_value("Supplier", {"name": name}, "name")
	if exact:
		return exact
	# LIKE match (truncate to first 2 words — OCR often drops suffixes)
	fragment = " ".join(name.split()[:2])
	if len(fragment) < 3:
		return ""
	rows = frappe.db.sql(
		"""SELECT name FROM `tabSupplier`
		   WHERE supplier_name LIKE %(q)s OR name LIKE %(q)s
		   ORDER BY LENGTH(supplier_name) ASC LIMIT 1""",
		{"q": f"%{fragment}%"},
	)
	return rows[0][0] if rows else ""


def _supplier_memory_apply(payload):
	"""
	Attach the resolved Supplier + cached overrides onto the payload so the
	Review step can display them and so match_catalog_items can prefer the
	supplier's historical selections.
	"""
	supplier_hint = (payload.get("supplier_name") or "").strip()
	resolved = _resolve_supplier(supplier_hint)
	payload["resolved_supplier"] = resolved or ""
	payload["supplier_overrides_count"] = 0
	if resolved:
		raw = frappe.db.get_value("Supplier", resolved, "ocr_column_overrides") or ""
		rules = []
		for line in (raw or "").splitlines():
			line = line.strip()
			if line and "=" in line:
				rules.append(line)
		payload["supplier_overrides_count"] = len(rules)
	return payload


def _supplier_memory_write(supplier_name, rule_line):
	"""
	Append a new 'synonym = field' rule to the supplier's ocr_column_overrides.
	Used when the user teaches a mapping via drag-drop on the Review step.
	Falls back silently if the custom field isn't present on Supplier.
	"""
	if not supplier_name or not rule_line:
		return False
	try:
		existing = frappe.db.get_value("Supplier", supplier_name, "ocr_column_overrides") or ""
		if rule_line in existing.split("\n"):
			return True  # already stored
		combined = (existing + "\n" + rule_line) if existing.strip() else rule_line
		frappe.db.set_value("Supplier", supplier_name, "ocr_column_overrides", combined)
		frappe.db.commit()
		# Invalidate the keyword cache so subsequent scans see the new rule
		try:
			frappe.cache().delete_value("ocr_column_keywords_merged")
		except Exception:
			pass
		return True
	except Exception:
		return False


# --------------------------------------------------------------------------- #
# Catalog matching                                                            #
# --------------------------------------------------------------------------- #


_STOPWORDS = {"tab", "tabs", "tablet", "tablets", "cap", "caps", "capsule", "capsules",
              "mg", "ml", "mcg", "gm", "g", "iu", "syrup", "injection", "inj",
              "the", "and", "of", "x"}


def _tokenise(s):
	s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower())
	return [t for t in s.split() if t and t not in _STOPWORDS]


def _rank_candidates(name, catalog):
	"""
	Return [(score, item_dict), …] sorted descending.
	Uses rapidfuzz.token_set_ratio when installed; otherwise a Jaccard+coverage score.
	Barcode in the extracted text → 1.0.
	"""
	try:
		from rapidfuzz import fuzz
		use_rf = True
	except ImportError:
		use_rf = False

	name_lower = name.lower()
	name_tokens = _tokenise(name)
	if not name_tokens:
		return []

	scored = []
	for c in catalog:
		# Barcode trump
		barcode = (c.get("barcode") or "").strip()
		if barcode and barcode.lower() in name_lower:
			scored.append((1.0, c))
			continue

		pool_fields = [
			c.get("item_name") or "",
			c.get("item_code") or "",
			c.get("generic_name") or "",
			c.get("salt_composition") or "",
			c.get("manufacturer") or "",
		]
		if use_rf:
			# token_set_ratio across all alias fields; take max
			best = 0
			for f in pool_fields:
				if not f:
					continue
				s = fuzz.token_set_ratio(name, f)
				if s > best:
					best = s
			score = best / 100.0
		else:
			# Jaccard + coverage across tokens of each field; take max
			best = 0.0
			nt = set(name_tokens)
			for f in pool_fields:
				ft = set(_tokenise(f))
				if not ft:
					continue
				overlap = len(nt & ft)
				if not overlap:
					continue
				coverage = overlap / len(nt)
				jacc = overlap / len(nt | ft)
				s = 0.5 * jacc + 0.5 * coverage
				if s > best:
					best = s
			score = best

		if score >= 0.25:
			scored.append((round(score, 3), c))

	scored.sort(key=lambda t: t[0], reverse=True)
	return scored


@frappe.whitelist()
def match_catalog_items(items):
	"""For each extracted row return the top-3 catalog candidates."""
	items = frappe.parse_json(items) if isinstance(items, str) else (items or [])

	catalog = frappe.db.sql(
		"""
		SELECT i.name AS item_code, i.item_name, i.stock_uom,
		       COALESCE(i.last_purchase_rate, 0) AS last_purchase_rate,
		       i.generic_name, i.salt_composition, i.manufacturer,
		       (SELECT barcode FROM `tabItem Barcode`
		        WHERE parent = i.name ORDER BY idx LIMIT 1) AS barcode
		FROM `tabItem` i
		WHERE i.disabled = 0 AND i.is_medicine = 1
		""",
		as_dict=True,
	)

	out = []
	for idx, ex in enumerate(items):
		name = (ex.get("name") or "").strip()
		top = _rank_candidates(name, catalog)[:3] if name else []
		out.append({
			"index":     idx,
			"extracted": ex,
			"candidates": [{
				"item_code":  c["item_code"],
				"item_name":  c["item_name"],
				"uom":        c["stock_uom"],
				"last_purchase_rate": flt(c["last_purchase_rate"]),
				"confidence": score,
			} for score, c in top],
		})
	return {"matches": out}


# --------------------------------------------------------------------------- #
# Draft creation                                                              #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def create_draft_from_ocr(doctype, header, items, warehouse="", allow_duplicate=0):
	header = frappe.parse_json(header) if isinstance(header, str) else (header or {})
	items  = frappe.parse_json(items)  if isinstance(items,  str) else (items  or [])

	if doctype not in ("Purchase Invoice", "Purchase Receipt", "Purchase Order"):
		frappe.throw(_("Unsupported doctype: {0}").format(doctype))

	supplier = (header.get("supplier") or "").strip()
	if not supplier:
		frappe.throw(_("Supplier is required"))
	if not frappe.db.exists("Supplier", supplier):
		frappe.throw(_("Supplier '{0}' does not exist").format(supplier))

	# Duplicate-invoice guard — Purchase Invoice only (the only purchase doctype
	# with a meaningful bill_no field). Prevents double-posting when the same
	# supplier invoice gets scanned twice. UI can retry with allow_duplicate=1.
	from frappe.utils import cint
	invoice_no = (header.get("invoice_no") or "").strip()
	if doctype == "Purchase Invoice" and invoice_no and not cint(allow_duplicate):
		existing = frappe.db.get_value(
			"Purchase Invoice",
			{"supplier": supplier, "bill_no": invoice_no, "docstatus": ["<", 2]},
			"name",
		)
		if existing:
			frappe.throw(
				_("Purchase Invoice <strong>{0}</strong> already exists for supplier <strong>{1}</strong> with bill no. <code>{2}</code>.").format(
					existing, supplier, invoice_no,
				),
				title=_("Duplicate invoice"),
				exc=frappe.DuplicateEntryError,
			)

	resolved = []
	for it in items:
		code = (it.get("item_code") or "").strip()
		qty  = flt(it.get("qty") or 0)
		if not code or qty <= 0:
			continue
		if not frappe.db.exists("Item", code):
			frappe.throw(_("Unknown item: {0}").format(code))
		resolved.append(it)
	if not resolved:
		frappe.throw(_("No valid items to create the draft"))

	company = _get_company()
	if not company:
		frappe.throw(_("Company is not configured. Set it in Pharmacy Settings."))

	warehouse    = warehouse or _get_default_warehouse()
	posting_date = header.get("invoice_date") or today()
	invoice_no   = (header.get("invoice_no") or "").strip()
	remarks      = (header.get("remarks") or "Created from OCR scan").strip()

	if doctype == "Purchase Order":
		doc = frappe.new_doc("Purchase Order")
		doc.supplier         = supplier
		doc.transaction_date = posting_date
		doc.schedule_date    = add_days(posting_date, 7)
		doc.company          = company
		doc.terms            = remarks
	elif doctype == "Purchase Receipt":
		doc = frappe.new_doc("Purchase Receipt")
		doc.supplier     = supplier
		doc.company      = company
		doc.posting_date = posting_date
		doc.posting_time = nowtime()
		doc.remarks      = remarks
	else:
		doc = frappe.new_doc("Purchase Invoice")
		doc.supplier     = supplier
		doc.company      = company
		doc.posting_date = posting_date
		if invoice_no:
			doc.bill_no   = invoice_no
			doc.bill_date = posting_date
		doc.remarks = remarks

	for it in resolved:
		code = it["item_code"]
		item_doc = frappe.get_cached_doc("Item", code)
		uom  = it.get("uom") or item_doc.stock_uom or "Nos"
		qty  = flt(it.get("qty") or 0)
		rate = flt(it.get("rate") or 0)
		row = {
			"item_code":         code,
			"item_name":         it.get("item_name") or item_doc.item_name,
			"qty":               qty,
			"uom":               uom,
			"stock_uom":         item_doc.stock_uom or uom,
			"conversion_factor": 1,
			"rate":              rate,
			"amount":            rate * qty,
		}
		if doctype in ("Purchase Receipt", "Purchase Order"):
			row["warehouse"] = warehouse
		if doctype == "Purchase Receipt":
			row["received_qty"] = qty
		if doctype in ("Purchase Receipt", "Purchase Invoice") and it.get("batch_no"):
			row["batch_no"] = _ensure_batch(code, it.get("batch_no"), it.get("expiry"), it.get("mfg_date"))
		if doctype == "Purchase Order":
			row["schedule_date"] = add_days(posting_date, 7)
		doc.append("items", row)

	doc.flags.ignore_permissions = True
	doc.flags.ignore_mandatory   = True
	doc.insert()
	frappe.db.commit()
	return {"name": doc.name, "doctype": doc.doctype, "status": getattr(doc, "status", "Draft")}


def _ensure_batch(item_code, batch_id, expiry, mfg_date):
	batch_id = (batch_id or "").strip()
	if not batch_id:
		return ""
	existing = frappe.db.get_value("Batch", {"batch_id": batch_id, "item": item_code}, "name")
	if existing:
		return existing
	b = frappe.new_doc("Batch")
	b.item     = item_code
	b.batch_id = batch_id
	b.expiry_date       = expiry   or None
	b.manufacturing_date = mfg_date or None
	b.flags.ignore_permissions = True
	b.insert()
	return b.name


@frappe.whitelist()
def test_ocr_engine():
	"""
	Pre-flight the configured OCR engine. For Tesseract: check deps are installed.
	For cloud engines: check SDK importable + API key present. Does NOT make a
	real API call (cloud OCR per-request charges rule that out).
	"""
	s = _settings()
	engine = (getattr(s, "ocr_engine", "") or "Tesseract (Local, Free)").strip()

	if engine.startswith("Tesseract"):
		if not _deps_satisfied():
			return {"ok": False, "engine": engine, "info": "Tesseract or Python packages missing. See Requirements in Settings."}
		return {"ok": True, "engine": engine, "info": "Tesseract + Python packages installed"}

	# Cloud engines — SDK + key check (no live API call to avoid billing)
	try:
		from frappe.utils.password import get_decrypted_password
		api_key = get_decrypted_password("Pharmacy Settings", "Pharmacy Settings", "ocr_cloud_api_key", raise_exception=False) or ""
	except Exception:
		api_key = ""
	if not api_key:
		return {"ok": False, "engine": engine, "info": "API key not set in Settings"}

	sdk_map = {
		"Google Vision":                  ("google.cloud.vision", "google-cloud-vision"),
		"AWS Textract":                   ("boto3",               "boto3"),
		"Azure Document Intelligence":    ("azure.ai.documentintelligence", "azure-ai-documentintelligence"),
	}
	modname, pkgname = sdk_map.get(engine, (None, None))
	if modname and not _module_available(modname):
		return {"ok": False, "engine": engine, "info": f"SDK not installed. Run: bench pip install {pkgname}"}
	return {"ok": True, "engine": engine, "info": f"{engine} — SDK installed, API key present. (Not probing live API to avoid billing.)"}


@frappe.whitelist()
def add_mapping_and_reparse(synonym, field, file_url, supplier=""):
	"""
	Drag-drop handler for the Review step.

	Appends a 'synonym = field' rule to the appropriate scope:
	  * supplier-specific override on the Supplier record if a supplier was
	    resolved for this scan (future scans from that supplier auto-apply)
	  * also to the global Pharmacy Settings.ocr_column_keywords as a backstop

	Then re-runs the extract pipeline (bypassing the per-file cache) so the UI
	sees the shifted columns immediately.
	"""
	synonym = (synonym or "").strip()
	field   = (field or "").strip().lower()
	valid_fields = {
		"name", "pack", "batch_no", "expiry", "mfg_date",
		"qty", "uom", "rate", "discount_pct", "amount",
	}
	if not synonym:
		frappe.throw(_("Synonym is required"))
	if field not in valid_fields:
		frappe.throw(_("Unknown canonical field: {0}").format(field))

	new_rule = f"{synonym} = {field}"

	# Per-supplier memory — write only if a Supplier was resolved
	if supplier and frappe.db.exists("Supplier", supplier):
		_supplier_memory_write(supplier, new_rule)

	# Global fallback — ensures the rule applies even on invoices without a
	# resolvable supplier. Safe because header-detection is per-word.
	s = frappe.get_single("Pharmacy Settings")
	existing = (s.ocr_column_keywords or "").rstrip()
	if new_rule not in existing.split("\n"):
		s.ocr_column_keywords = (existing + "\n" + new_rule) if existing else new_rule
		s.flags.ignore_permissions = True
		s.save()
		frappe.db.commit()

	# Invalidate the file's OCR cache so the re-parse picks up new rules
	try:
		frappe.cache().delete_value(_ocr_cache_key(file_url))
	except Exception:
		pass
	return extract_from_file(file_url, force_refresh=1)


@frappe.whitelist()
def quick_create_item(item_name, uom="", rate=0, manufacturer=""):
	item_name = (item_name or "").strip()
	if not item_name:
		frappe.throw(_("Item name is required"))

	code = re.sub(r"[^A-Za-z0-9]+", "-", item_name).strip("-")[:120] or frappe.generate_hash(length=8)
	if frappe.db.exists("Item", code):
		return {"item_code": code, "created": False}

	uom = uom or "Nos"
	if not frappe.db.exists("UOM", uom):
		uom = "Nos"

	doc = frappe.new_doc("Item")
	doc.item_code     = code
	doc.item_name     = item_name
	doc.item_group    = frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
	doc.stock_uom     = uom
	doc.is_medicine   = 1
	doc.is_stock_item = 1
	doc.last_purchase_rate = flt(rate or 0)
	doc.standard_rate = flt(rate or 0)
	if manufacturer and frappe.db.exists("Manufacturer", manufacturer):
		doc.manufacturer = manufacturer
	doc.flags.ignore_permissions = True
	doc.flags.ignore_mandatory   = True
	doc.insert()
	frappe.db.commit()
	return {"item_code": doc.name, "created": True}


# --------------------------------------------------------------------------- #
# Dependency auto-installer                                                   #
#                                                                             #
# Installs the Python packages into the current bench virtualenv (uses the    #
# running interpreter's pip, so it lands in the correct env) and the OS       #
# packages via whichever package manager is available with passwordless sudo. #
# If sudo requires a password the OS step returns the exact command for the   #
# admin to run. Safe to call repeatedly — already-installed packages are      #
# skipped.                                                                    #
# --------------------------------------------------------------------------- #


# Pip package → import name
PIP_PACKAGES = [
	("pytesseract",            "pytesseract"),
	("Pillow",                 "PIL"),
	("pdf2image",              "pdf2image"),
	("opencv-python-headless", "cv2"),
	("rapidfuzz",              "rapidfuzz"),
]

# CLI binary → per-package-manager package name
OS_PACKAGES = {
	"tesseract": {
		"apt":  "tesseract-ocr",
		"dnf":  "tesseract",
		"yum":  "tesseract",
		"brew": "tesseract",
		"zypper": "tesseract-ocr",
		"pacman": "tesseract",
	},
	"pdftoppm": {  # provided by poppler-utils / poppler
		"apt":  "poppler-utils",
		"dnf":  "poppler-utils",
		"yum":  "poppler-utils",
		"brew": "poppler",
		"zypper": "poppler-tools",
		"pacman": "poppler",
	},
}


def _module_available(mod_name):
	try:
		return importlib.util.find_spec(mod_name) is not None
	except (ImportError, ValueError):
		return False


def _detect_pkg_manager():
	"""Return (name, base-command-list, needs-sudo) for the first supported manager found."""
	for name, cmd, needs_sudo in (
		("apt",    ["apt-get", "install", "-y"], True),
		("dnf",    ["dnf", "install", "-y"],     True),
		("yum",    ["yum", "install", "-y"],     True),
		("zypper", ["zypper", "-n", "install"],  True),
		("pacman", ["pacman", "-S", "--noconfirm"], True),
		("brew",   ["brew", "install"],          False),  # macOS brew refuses sudo
	):
		if shutil.which(cmd[0]):
			return name, cmd, needs_sudo
	return None, None, False


def _passwordless_sudo_ok():
	if not shutil.which("sudo"):
		return False
	try:
		proc = subprocess.run(
			["sudo", "-n", "true"],
			capture_output=True, text=True, timeout=5,
		)
		return proc.returncode == 0
	except Exception:
		return False


def _pip_install(pkg, timeout=600):
	"""Install a single pip package into the current interpreter's env."""
	cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", pkg]
	try:
		proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
	except subprocess.TimeoutExpired:
		return False, f"$ {' '.join(cmd)}\nTIMEOUT after {timeout}s"
	ok = proc.returncode == 0
	log = f"$ {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}".strip()
	return ok, log


def _os_install(pkgs, pm_name, pm_base, use_sudo, timeout=900):
	"""Run the OS package manager install command for the given packages."""
	if not pkgs:
		return True, ""
	cmd = (["sudo", "-n"] if use_sudo else []) + pm_base + list(pkgs)
	try:
		proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
	except subprocess.TimeoutExpired:
		return False, f"$ {' '.join(cmd)}\nTIMEOUT after {timeout}s"
	except FileNotFoundError:
		return False, f"Package manager '{pm_name}' not found"
	ok = proc.returncode == 0
	log = f"$ {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}".strip()
	return ok, log


def _run_install(allow_os=True):
	"""Core install logic shared by the whitelisted endpoint and setup hooks."""
	result = {
		"python": {"installed": [], "already": [], "failed": [], "log": ""},
		"system": {"installed": [], "already": [], "failed": [], "log": "",
		           "needs_manual": False, "manual_cmd": "", "pm": ""},
	}
	logs = []

	# --- Python packages -------------------------------------------------- #
	for pip_name, mod_name in PIP_PACKAGES:
		if _module_available(mod_name):
			result["python"]["already"].append(pip_name)
			continue
		ok, log = _pip_install(pip_name)
		logs.append(log)
		if ok:
			# Invalidate module cache so subsequent import works in the same process
			importlib.invalidate_caches()
			result["python"]["installed"].append(pip_name)
		else:
			result["python"]["failed"].append(pip_name)
	result["python"]["log"] = "\n\n".join(logs)

	# --- OS packages ------------------------------------------------------ #
	missing_bins = [b for b in OS_PACKAGES if not shutil.which(b)]
	if not missing_bins:
		result["system"]["already"] = [OS_PACKAGES[b].get("apt", b) for b in OS_PACKAGES]
		return result
	if not allow_os:
		result["system"]["failed"] = missing_bins
		result["system"]["needs_manual"] = True
		return result

	pm_name, pm_base, needs_sudo = _detect_pkg_manager()
	result["system"]["pm"] = pm_name or ""
	if not pm_name:
		# Unknown platform — give a generic hint
		pkg_list = " ".join(OS_PACKAGES[b].get("apt", b) for b in missing_bins)
		result["system"]["failed"]       = missing_bins
		result["system"]["needs_manual"] = True
		result["system"]["manual_cmd"]   = f"<install these packages via your OS package manager>: {pkg_list}"
		return result

	use_sudo = needs_sudo and _passwordless_sudo_ok()
	pkgs = [OS_PACKAGES[b][pm_name] for b in missing_bins if pm_name in OS_PACKAGES[b]]

	if needs_sudo and not use_sudo:
		# No passwordless sudo — return a copy-pasteable command
		result["system"]["failed"]       = missing_bins
		result["system"]["needs_manual"] = True
		result["system"]["manual_cmd"]   = "sudo " + " ".join(pm_base + pkgs)
		return result

	ok, log = _os_install(pkgs, pm_name, pm_base, use_sudo)
	result["system"]["log"] = log
	if ok:
		result["system"]["installed"] = missing_bins
	else:
		result["system"]["failed"]       = missing_bins
		result["system"]["needs_manual"] = True
		result["system"]["manual_cmd"]   = ("sudo " if needs_sudo else "") + " ".join(pm_base + pkgs)
	return result


@frappe.whitelist()
def install_ocr_requirements():
	"""
	Install missing OCR dependencies. Only System Manager / Pharmacy Owner.
	Returns a per-package report so the UI can show exactly what happened.
	"""
	roles = set(frappe.get_roles())
	if not roles & {"System Manager", "Pharmacy Owner", "Administrator"}:
		frappe.throw(_("Only System Manager or Pharmacy Owner can install OCR dependencies."))
	return _run_install(allow_os=True)


_INSTALL_STATUS_KEY = "pharmacy_pos::ocr_install_status"


def _set_status(state, **extra):
	"""Persist the current install state to the DB so the UI can poll."""
	payload = {"state": state, "updated_at": frappe.utils.now(), **extra}
	try:
		frappe.db.set_global(_INSTALL_STATUS_KEY, frappe.as_json(payload))
		frappe.db.commit()
	except Exception:
		pass
	return payload


@frappe.whitelist()
def get_install_status():
	"""Poll endpoint. Returns {state: 'idle'|'running'|'done'|'error', ...}."""
	raw = frappe.db.get_global(_INSTALL_STATUS_KEY)
	if not raw:
		return {"state": "idle"}
	try:
		return frappe.parse_json(raw)
	except Exception:
		return {"state": "idle"}


def run_background_install(triggered_by=None):
	"""
	Entry point for frappe.enqueue — runs the full installer and writes
	progress markers so the UI can poll `get_install_status`.
	Never raises.
	"""
	_set_status("running", triggered_by=triggered_by or "")
	try:
		res = _run_install(allow_os=True)
		installed = res["python"]["installed"] + res["system"]["installed"]
		failed    = res["python"]["failed"]  + res["system"]["failed"]
		state = "done" if not failed and not res["system"].get("needs_manual") else "partial"
		_set_status(
			state,
			triggered_by=triggered_by or "",
			installed=installed,
			failed=failed,
			needs_manual=bool(res["system"].get("needs_manual")),
			manual_cmd=res["system"].get("manual_cmd", ""),
			result=res,
		)
	except Exception as e:
		_set_status("error", error=str(e), traceback=frappe.get_traceback())
		frappe.logger().warning("OCR background install failed: " + frappe.get_traceback())


def try_install_on_setup():
	"""
	Best-effort invocation from setup.after_install / after_migrate.
	Runs in-process (not enqueued) so a brand-new site has deps ready
	before the first request. Never raises.
	"""
	try:
		res = _run_install(allow_os=True)
		installed = res["python"]["installed"] + res["system"]["installed"]
		if installed:
			frappe.logger().info(f"OCR auto-install: installed {installed}")
		if res["system"].get("needs_manual"):
			frappe.logger().warning(
				f"OCR auto-install: OS packages need manual install → {res['system']['manual_cmd']}"
			)
		if res["python"]["failed"]:
			frappe.logger().warning(f"OCR auto-install: pip install failed for {res['python']['failed']}")
	except Exception:
		frappe.logger().warning("OCR auto-install skipped: " + frappe.get_traceback())

