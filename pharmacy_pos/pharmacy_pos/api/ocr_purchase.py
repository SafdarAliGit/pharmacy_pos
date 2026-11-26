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
	"name": "name", "description": "name", "item": "name", "items": "name",
	"particulars": "name", "product": "name", "products": "name", "service": "name",
	"services": "name", "productservice": "name", "productdescription": "name",
	"medicine": "name", "drug": "name", "itemname": "name", "itemdescription": "name",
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
	# uom — detected so we can preserve it in the Qty cell (strip "TBS" etc.)
	"uom": "uom", "unit": "uom",
	# rate
	"rate": "rate", "price": "rate", "unitprice": "rate", "mrp": "rate", "tp": "rate",
	"tradeprice": "rate", "netrate": "rate",
	# discount
	"disc": "discount_pct", "discount": "discount_pct", "disc%": "discount_pct",
	# amount
	"amount": "amount", "total": "amount", "value": "amount", "linetotal": "amount",
	"netamount": "amount", "grosstotal": "amount", "taxablevalue": "amount",
	# Columns we don't store but still want to DETECT so their x-band doesn't
	# pollute adjacent columns (e.g. HSN codes drifting into Expiry):
	"sr": "_sr", "srno": "_sr", "slno": "_sr", "sno": "_sr", "serial": "_sr",
	"hsn": "_hsn", "hsnsac": "_hsn", "sac": "_hsn", "hsncode": "_hsn",
	# Pack-count column on our own PO/PI print formats — distinct from
	# "Pack Size". Detected so it doesn't drift into the Qty band.
	"packs": "_packs", "packcount": "_packs",
	# "Billed Qty" / "BilledQty" on Purchase Order print — tracked separately
	# so its value never collides with the primary qty column.
	"billed": "_billed", "billedqty": "_billed",
	# Currency-unit tag appearing as "(PKR)" / "(Rs)" / "(USD)" next to the
	# Amount column. Detected purely to protect the amount band.
	"pkr": "_cur", "rs": "_cur", "usd": "_cur", "aed": "_cur", "sar": "_cur",
	# Purchase-specific rate / amount synonyms used in our own print formats.
	"purch": "rate", "purchrate": "rate", "purchaserate": "rate",
	"loose": "_qual",  # qualifier word in "Qty(loose)", "Rate(loose)"
}


# When two different OCR'd header tokens map to the same canonical field, the
# higher-priority token wins. This matters for pharmacy purchase invoices where
# both "MRP" and "Rate" columns appear — we want the trade "Rate" (cheaper),
# not the retail "MRP". Default (no entry) is 5.
HEADER_PRIORITY = {
	# rate family — exact "rate"/"price" preferred over retail "MRP"
	"rate": 10, "tradeprice": 10, "netrate": 10, "unitprice": 9, "price": 9,
	"tp": 7, "mrp": 3,
	# amount family — "amount" / "total" / "netamount" preferred over bare "value"
	"amount": 10, "netamount": 10, "linetotal": 10, "grosstotal": 10, "total": 8,
	"taxablevalue": 7, "value": 4,
}


def _norm_header_token(t):
	return re.sub(r"[^a-z0-9]+", "", t.lower())


def _alt_header_tokens(text):
	"""
	Candidate normalised tokens for one OCR'd header word.

	Headers on our own PO/PI print formats (and many suppliers) use
	compound forms like ``BilledQty`` and parenthetical qualifiers like
	``Qty(loose)``, ``Rate(loose)``, ``Amount (PKR)``. The raw concat
	normaliser only produces ``billedqty`` / ``qtyloose`` etc., which
	don't match canonical fields. Return the raw token *and* a few
	fallbacks (strip parens, CamelCase split) so each piece gets a shot
	at the keyword map.
	"""
	out = []
	seen = set()
	def _push(tok):
		if tok and tok not in seen and len(tok) >= 2:
			seen.add(tok)
			out.append(tok)

	primary = _norm_header_token(text)
	if primary:
		_push(primary)
	# Drop parenthetical suffix: "Qty(loose)" → "Qty"
	stem = re.sub(r"\([^)]*\)", "", text).strip(" .,:;|[]{}")
	_push(_norm_header_token(stem))
	# Split on whitespace / punctuation AND camelCase transitions
	for piece in re.split(r"(?<=[a-z])(?=[A-Z])|[\s_\-./]+", stem or text):
		_push(_norm_header_token(piece))
	return out


def _lookup_header_field(text, kw_map):
	"""Return (matched_field, matched_token) for an OCR'd word, trying the
	primary normalised form first and then CamelCase / parenthetical
	fallbacks. Returns (None, None) if nothing matches."""
	for cand in _alt_header_tokens(text):
		field = kw_map.get(cand)
		if field:
			return field, cand
	return None, None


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
	(start_idx, end_idx, columns) where columns is a list of
	(x_start, x_end, field, center) in left→right order, or (None, None, None)
	if no reasonable header was found.
	"""
	for idx in range(min(len(lines), 60)):
		# Consider the current line, merged current + next (handles two-line
		# stacked headers like "Item / Code"), and a 3-line span (common when
		# a logo band splits a header into three fragments). More spans mean
		# more tolerance to decorative pre-matting that Tesseract merges into
		# the header row.
		for span in (1, 2, 3):
			if idx + span > len(lines):
				continue
			words = []
			for ln in lines[idx: idx + span]:
				words.extend(ln["words"])
			if not words:
				continue
			hits = []
			for w in words:
				field, matched_tok = _lookup_header_field(w["text"], kw_map)
				if field:
					center = w["left"] + w["width"] // 2
					pri    = HEADER_PRIORITY.get(matched_tok, 5)
					hits.append((center, field, w, pri))
			if not hits:
				continue
			# Dedup by field. When two tokens claim the same canonical field
			# (e.g. "MRP" and "Rate" both want "rate"), the higher-priority
			# token wins. Ties broken by leftmost occurrence.
			seen = {}
			for center, field, w, pri in hits:
				if field not in seen or pri > seen[field][2]:
					seen[field] = (center, w, pri)
			# Minimum bar: 2 real (non-marker) columns, at least one numeric.
			# Marker fields (_sr, _hsn) exist to carve out x-bands but don't
			# count toward the "is this really a header" check.
			real = {f for f in seen if not f.startswith("_")}
			numeric = {"qty", "rate", "amount", "discount_pct"}
			if len(real) < 2 or not (real & numeric):
				continue
			# If we only have 2 and neither is name, skip (likely totals row)
			if len(real) == 2 and "name" not in real and "qty" not in real:
				continue
			# Build left→right column list. Each column keeps its header word's
			# center so the row parser can use closest-column assignment (more
			# tolerant than strict midpoint ranges when data drifts).
			cols = sorted([(c, f, w) for f, (c, w, _p) in seen.items()], key=lambda t: t[0])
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
				result.append((x_start, x_end, field, center))
			return idx, idx + span - 1, result
	return None, None, None


def _cell(ws, x_start, x_end):
	parts = [w["text"] for w in ws if x_start <= (w["left"] + w["width"] // 2) < x_end]
	return " ".join(parts).strip()


def _row_cells_closest(ws, cols):
	"""
	Assign each word in a data row to the column whose header-center x it's
	closest to. More forgiving than strict midpoint ranges: a batch number
	printed slightly to the right of the "Batch" header still lands in the
	batch column instead of being silently dropped.
	"""
	centers = [c[3] for c in cols]
	cells = ["" for _ in cols]
	if not centers:
		return cells
	for w in ws:
		cx = w["left"] + w["width"] // 2
		best = min(range(len(centers)), key=lambda i: abs(centers[i] - cx))
		cells[best] = (cells[best] + " " + w["text"]).strip()
	return cells


def _merge_wrapped_name_lines(lines, header_idx, cols):
	"""
	Fold name-only wrapped lines into their numeric row before cell extraction.
	A line is an *anchor* if any of its words sits near a qty/rate/amount header
	center and parses as a positive number. A line is a *continuation* if every
	word's x-center falls inside the Item column's x-range and no word is a
	positive number. Each continuation is attached to the nearest anchor by
	vertical midpoint distance; when two anchors compete, the nearer one must be
	clearly closer (gap_near < 0.6 * gap_far) or the line is left alone. The
	body list is cut at the first footer keyword so stray lines like "Thank you"
	below the table can't hijack the last anchor.
	"""
	name_range = None
	numeric_centers = []
	for (x_start, x_end, field, center) in cols:
		if field == "name":
			name_range = (x_start, x_end)
		if field in ("qty", "rate", "amount"):
			numeric_centers.append(center)
	body = lines[header_idx + 1:]
	if not name_range or not numeric_centers or len(body) < 2:
		return body

	stop_re = re.compile(
		r"\b(?:sub\s*total|gross\s*total|grand\s*total|net\s*total|net\s*amount|"
		r"total\s*amount|total\s*payable|payable|balance\s+due|s[/\s]*tax|"
		r"[csiu]?gst|vat|cess|hsn\s*/?\s*sac|taxable\s+value|round(?:ing|\s*off)?|"
		r"advance\s+paid|received\s+amount|signature|thank\s*you|"
		r"terms\s+and\s+conditions)\b", re.I,
	)
	cutoff = len(body)
	for i, ln in enumerate(body):
		if stop_re.search(ln["text"].lower()):
			cutoff = i
			break
	body = body[:cutoff]
	if len(body) < 2:
		return body

	heights = sorted(l["bottom"] - l["top"] for l in body if l["bottom"] > l["top"])
	med_h = heights[len(heights) // 2] if heights else 20
	max_attach_gap = med_h * 4
	name_xs, name_xe = name_range

	# A "numeric-looking" token is one that parses as a number after stripping
	# wrappers (parens, currency marks, trailing %). We accept zero values
	# ("0.0", "0%") because header-detected columns often print zeros for empty
	# cells but their presence still identifies the line as a data row.
	numeric_tok_re = re.compile(r"^-?\d+(?:\.\d+)?$")
	def _is_numeric_token(txt):
		t = re.sub(r"[\s,$€£₹%()]", "", txt or "")
		return bool(numeric_tok_re.match(t))

	def is_anchor(ln):
		# Any numeric word sitting past the Item column's right edge means this
		# is a data row, regardless of whether a specific qty/rate/amount column
		# header was detected.
		for w in ln["words"]:
			cx = w["left"] + w["width"] // 2
			if cx >= name_xe and _is_numeric_token(w["text"]):
				return True
		return False

	def is_name_continuation(ln):
		if not ln["words"]:
			return False
		for w in ln["words"]:
			cx = w["left"] + w["width"] // 2
			if cx < name_xs or cx >= name_xe:
				return False
			if _is_numeric_token(w["text"]):
				return False
		return True

	anchors_idx = [i for i, ln in enumerate(body) if is_anchor(ln)]
	if not anchors_idx:
		return body
	conts_idx = [
		i for i, ln in enumerate(body)
		if i not in anchors_idx and is_name_continuation(ln)
	]
	if not conts_idx:
		return body

	absorbed = set()
	injections = {ai: [] for ai in anchors_idx}
	for ci in conts_idx:
		cmid = (body[ci]["top"] + body[ci]["bottom"]) // 2
		gaps = sorted(
			(abs(((body[ai]["top"] + body[ai]["bottom"]) // 2) - cmid), ai)
			for ai in anchors_idx
		)
		near_gap, near_ai = gaps[0]
		if near_gap > max_attach_gap:
			continue
		if len(gaps) >= 2:
			far_gap = gaps[1][0]
			if far_gap > 0 and near_gap >= 0.6 * far_gap:
				continue  # ambiguous — leave untouched
		injections[near_ai].append(ci)
		absorbed.add(ci)

	out = []
	for i, ln in enumerate(body):
		if i in absorbed:
			continue
		if i in injections and injections[i]:
			merged = list(ln["words"])
			for ci in injections[i]:
				merged.extend(body[ci]["words"])
			merged.sort(key=lambda w: (w["top"], w["left"]))
			new_ln = dict(ln)
			new_ln["words"] = merged
			new_ln["text"] = " ".join(w["text"] for w in merged)
			out.append(new_ln)
		else:
			out.append(ln)
	return out


def _parse_table(lines, header_idx, cols):
	"""Extract item rows under a detected header, until a total/footer line."""
	items = []
	# Strict stop phrases — require a word boundary and no mixed-content row.
	# Note: (?:[csiu]?gst) covers CGST/SGST/IGST/UGST (plain \bgst\b missed
	# them because "I"/"C"/"S"/"U" is a word char adjacent to "G").
	stop_re = re.compile(
		r"\b(?:sub\s*total|gross\s*total|grand\s*total|net\s*total|net\s*amount|"
		r"total\s*amount|total\s*payable|payable|balance\s+due|s[/\s]*tax|"
		r"[csiu]?gst|vat|cess|hsn\s*/?\s*sac|taxable\s+value|round(?:ing|\s*off)?|"
		r"advance\s+paid|received\s+amount|signature|thank\s*you|"
		r"terms\s+and\s+conditions)\b", re.I,
	)
	# A valid product-name token must contain at least 2 consecutive letters —
	# otherwise it's a row of HSN codes / tax numbers / separators.
	name_has_letters_re = re.compile(r"[A-Za-z]{2,}")
	header_bottom = lines[header_idx]["bottom"]
	body_lines = _merge_wrapped_name_lines(lines, header_idx, cols)
	for ln in body_lines:
		text = ln["text"]
		low  = text.lower()
		# Row looks like a footer / summary and doesn't also look like an item
		if stop_re.search(low) and not re.search(r"[a-zA-Z]{3,}\s+\d+\s+[\d.,]", text):
			break
		if not text.strip():
			continue
		if ln["top"] - header_bottom > 3000:
			break

		# Closest-column assignment catches data cells that drift outside the
		# strict header-midpoint ranges (common cause of empty Batch/Expiry/
		# Qty/Rate cells on hand-aligned invoices).
		row_cells = _row_cells_closest(ln["words"], cols)
		row = {cols[i][2]: row_cells[i] for i in range(len(cols))}
		name = (row.get("name") or "").strip()
		# Strip row-number prefix ("1.", "2)", "3 ]") and leading/trailing
		# table-border artifacts ("[", "|") that Tesseract reads as part of
		# the name cell when the row has a Sr. No. column we couldn't detect.
		name = re.sub(r"^\s*\d+\s*[.)\]\[|:\-]*\s*", "", name)
		# Trim table-border / separator chars only. Parens are kept so pack
		# info like "(200ml)" / "(30g)" survives.
		name = name.strip(" .,|[]{}:")
		# Collapse whitespace introduced by merged wrapped-name lines and
		# tighten the gap around parens so "Cefspan DS Syp ( Cefixime )" reads
		# as "Cefspan DS Syp (Cefixime)".
		name = re.sub(r"\s+", " ", name)
		name = re.sub(r"\(\s+", "(", name)
		name = re.sub(r"\s+\)", ")", name)
		if not name or len(name) < 2:
			continue
		# Pure-digit / HSN-code "names" (e.g. "30042019, 30045031") sneak in
		# when a tax-summary row sits in the same column band as items.
		if not name_has_letters_re.search(name):
			continue
		# Require a numeric signal — either qty, rate, or amount must be a number
		qty_raw = row.get("qty", "")
		qty    = _num(qty_raw)
		rate   = _num(row.get("rate"))
		# When the Disc column isn't detected (its header often prints in a
		# tiny font that Tesseract drops), the Disc value drifts into the
		# amount cell — e.g. "10.00 360.00". The real line total has the
		# larger magnitude, so prefer the max decimal in that case.
		amount_raw = str(row.get("amount") or "")
		amount = _num(amount_raw)
		decimals = re.findall(r"[\d,]+\.\d{2}", amount_raw)
		if len(decimals) >= 2:
			amount = max(_num(x) for x in decimals)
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
		# UOM: prefer a dedicated column; else pull a trailing unit code out
		# of the Qty cell (e.g. "10 TBS" → qty=10, uom="TBS").
		uom = (row.get("uom") or "").strip()
		if not uom and isinstance(qty_raw, str):
			m = re.search(r"\b([A-Za-z]{2,10})\b\s*$", qty_raw.strip())
			if m:
				uom = m.group(1)
		items.append({
			"name":         name,
			"pack":         row.get("pack", ""),
			"batch_no":     row.get("batch_no", ""),
			"expiry":       _norm_date(row.get("expiry", "")),
			"mfg_date":     _norm_date(row.get("mfg_date", "")),
			"qty":          qty,
			"uom":          uom,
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


# Pack sizes commonly printed in pharmacy invoices.
# Parenthesised form — catches (200ml), (30g), (10x10) AND mis-OCR'd variants
# like "(200m!)" where Tesseract dropped a letter. Any parens containing a
# digit counts; _extract_row_metadata cleans up the content afterward.
_PACK_RE = re.compile(r"\(\s*([^)]*\d[^)]*?)\s*\)")
# Bare form — ONLY "10x10", "10's", or trailing size suffixes WITHOUT a
# dosage unit. "500 mg" / "100ml" are strengths that belong in the item
# name, not the pack column — leave them alone and let the user put them
# in pack manually if needed.
_PACK_BARE_RE = re.compile(r"\b(\d+\s*x\s*\d+|\d+\s*'s)\b", re.I)

# "10PKG" / "100NOS" / "5STRIP" — alphanumeric qty+uom fragments. Captured
# so we can split them into qty + uom instead of leaving them glued inside
# the item name. Letters after a run of digits count as UOM only when they
# match a known pharmacy unit vocabulary.
_UOM_WORDS = (
	"nos|pcs|strip|strips|tab|tabs|tablet|tablets|cap|caps|capsule|capsules|"
	"pkg|pack|packs|bot|bottle|bottles|vial|vials|amp|amps|ampoule|ampoules|"
	"box|boxes|tbs|unit|units|pieces|sachet|sachets|tube|tubes|roll|rolls"
)
_QTY_UOM_RE = re.compile(rf"\b(\d+(?:\.\d+)?)\s*({_UOM_WORDS})\b", re.I)

# Pharmacy batch codes: alphanumeric tokens of 4-12 chars with at least one
# letter AND at least one digit (pure numbers are HSN codes or quantities;
# pure letters are usually brand fragments). Allow a leading "B#", "B.", "LOT:"
# prefix which we strip.
_BATCH_RE = re.compile(
	r"(?:B[#.\-]?|L(?:OT)?[.:\-]?|Batch[:\-]?\s*)?([A-Z]{1,4}[-]?\d{2,8}[A-Z]?|\d{2,4}[A-Z]{1,4}\d*)",
	re.I,
)

# HSN / SAC tax codes are 4-8 pure digits. These show up mid-row on Indian
# pharmacy invoices (e.g. "30045031" for drugs) and get mistaken for amounts.
_HSN_RE = re.compile(r"\b(\d{4,8})\b")


def _find_all_dates(text):
	"""Extract every recognisable date in `text`, in order of appearance.
	Returns a list of (ISO-date, match-span) tuples. Used by the fallback
	item parser to pull mfg/expiry out of each row."""
	hits = []
	seen_spans = set()
	def take(m, iso):
		span = (m.start(), m.end())
		# Avoid double-counting the same span across pattern variants.
		if span in seen_spans:
			return
		seen_spans.add(span)
		hits.append((iso, span))
	for m in _DATE_YMD.finditer(text):
		y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
		if 1 <= mo <= 12 and 1 <= d <= 31 and 1900 < y < 2100:
			take(m, f"{y:04d}-{mo:02d}-{d:02d}")
	for m in _DATE_MONTH.finditer(text):
		d = int(m.group(1)); mo = _MONTHS[m.group(2).lower()[:3]]; y = int(m.group(3))
		if y < 100:
			y += 2000
		if 1 <= d <= 31 and 1900 < y < 2100:
			take(m, f"{y:04d}-{mo:02d}-{d:02d}")
	for m in _DATE_DMY.finditer(text):
		a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
		if y < 100:
			y += 2000
		if 1 <= a <= 31 and 1 <= b <= 12 and 1900 < y < 2100:
			take(m, f"{y:04d}-{b:02d}-{a:02d}")
		elif 1 <= b <= 31 and 1 <= a <= 12 and 1900 < y < 2100:
			take(m, f"{y:04d}-{a:02d}-{b:02d}")
	for m in _DATE_MONTH_YEAR.finditer(text):
		mo = _MONTHS[m.group(1).lower()[:3]]
		y  = int(m.group(2))
		if y < 100:
			y += 2000
		if 1 <= mo <= 12 and 1900 < y < 2100:
			take(m, f"{y:04d}-{mo:02d}-01")
	# Sort by span start so we return dates left-to-right.
	hits.sort(key=lambda t: t[1][0])
	return hits


def _extract_row_metadata(raw):
	"""
	Pull batch / pack / mfg_date / expiry from a single invoice row and
	return (cleaned_text, metadata). The cleaned text has the metadata
	removed so the downstream regex can focus on name + qty/rate/amount
	without stray tokens polluting the numeric columns.

	Rules:
	  * Pack: text in parens like "(200ml)" or bare "10x10" / "100ml".
	  * Dates: if 2+ dates present, earliest = mfg_date, latest = expiry.
	           If only 1, assume expiry (mfg is less commonly printed).
	  * Batch: alphanumeric token (letters + digits mixed). Skip HSN-looking
	           pure-digit tokens of 4-8 digits.
	  * HSN removal: strip tokens like "30045031" so they don't get parsed
	    as amounts.

	Generic across layouts — safe to apply before or after column-based parse.
	"""
	meta = {"pack": "", "batch_no": "", "mfg_date": "", "expiry": "",
	        "qty_hint": 0, "uom_hint": ""}
	cleaned = raw

	# --- Pack ---------------------------------------------------------- #
	m = _PACK_RE.search(cleaned)
	if m:
		# Clean up common OCR corruptions inside the parens:
		#   "200m!" → "200ml" (! is a mis-read l)
		#   "200mi" → "200ml" (i is a mis-read l)
		#   "30g."  → "30g"
		pack_raw = m.group(1).strip().rstrip(".,")
		# "200m!" / "200mi" / "200m|" → "200ml". These are common Tesseract
		# mis-reads of a trailing lowercase l on pack-size labels. No trailing
		# \b anchor — end-of-string after non-word char doesn't count as a
		# boundary and would make the substitution silently no-op.
		pack_raw = re.sub(r"(\d+\s*m)[!1iI|](?![a-z])", r"\1l", pack_raw, flags=re.I)
		meta["pack"] = pack_raw
		cleaned = cleaned[:m.start()] + " " + cleaned[m.end():]
	else:
		m2 = _PACK_BARE_RE.search(cleaned)
		if m2:
			# Only accept bare pack if it's AFTER at least one letter (otherwise
			# it's probably the qty).
			if re.search(r"[A-Za-z]", cleaned[:m2.start()]):
				meta["pack"] = m2.group(1).strip()
				cleaned = cleaned[:m2.start()] + " " + cleaned[m2.end():]

	# --- Qty + UOM fragment ("10PKG" / "5 STRIP") -------------------- #
	# These glue a number and a UOM word together. Split them out so the
	# regex parser sees "10" as a number instead of letting "10PKG" ride
	# along inside the item name.
	m3 = _QTY_UOM_RE.search(cleaned)
	if m3:
		meta["qty_hint"] = flt(m3.group(1))
		meta["uom_hint"] = m3.group(2).upper()
		# Remove the whole fragment so the trailing-numbers regex isn't
		# fooled into treating the qty as part of a 3-number MRP+Rate column
		# layout. The qty is preserved in meta["qty_hint"].
		cleaned = cleaned[:m3.start()] + " " + cleaned[m3.end():]

	# --- Dates --------------------------------------------------------- #
	# Run date extraction on the ORIGINAL text (so we don't re-match stripped
	# chars), then remove matched spans from `cleaned` using the ORIGINAL
	# offsets. We re-compute dates against `cleaned` after pack removal to
	# keep offsets consistent — pack removal above preserves length by
	# inserting a single space in its place.
	dates = _find_all_dates(cleaned)
	if dates:
		if len(dates) >= 2:
			meta["mfg_date"] = dates[0][0]
			meta["expiry"]   = dates[-1][0]
		else:
			meta["expiry"] = dates[0][0]
		# Strip all date spans from cleaned (right-to-left so indices hold).
		for _iso, (s, e) in sorted(dates, key=lambda t: -t[1][0]):
			cleaned = cleaned[:s] + " " + cleaned[e:]

	# --- HSN removal --------------------------------------------------- #
	# Drop 4-8 digit numeric tokens — on Indian pharmacy invoices these are
	# almost always HSN codes (e.g. "30045031"). Keep shorter all-digit tokens
	# (quantities) and longer ones (phone fragments elsewhere).
	def _hsn_sub(m):
		tok = m.group(1)
		# HSN codes are typically 6 or 8 digits. 4-5 digit pure-numeric
		# "words" in an item row are usually noise too.
		if 4 <= len(tok) <= 8:
			return " "
		return tok
	cleaned = _HSN_RE.sub(_hsn_sub, cleaned)

	# --- Batch --------------------------------------------------------- #
	# Scan for an alphanumeric token with BOTH letters and digits that isn't
	# a date fragment (already stripped) and isn't inside the pack (stripped).
	for m in _BATCH_RE.finditer(cleaned):
		tok = m.group(1)
		if not tok:
			continue
		# Require mixed alphanumerics.
		if not (re.search(r"[A-Za-z]", tok) and re.search(r"\d", tok)):
			continue
		# Skip obvious units (e.g. "200ml", "10x10" — already handled in pack).
		if re.fullmatch(r"\d+(?:ml|mg|g|gm|mcg|iu|x\d+)", tok, re.I):
			continue
		meta["batch_no"] = tok.upper()
		cleaned = cleaned[:m.start(1)] + " " + cleaned[m.end(1):]
		break

	# Collapse residual whitespace / pipes / separator chars so the downstream
	# qty-rate-amount regex sees a clean "<name>  <nums>" layout.
	cleaned = re.sub(r"[|]+", " ", cleaned)
	cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
	return cleaned, meta


def _parse_items_fallback(lines):
	"""
	Column-less parser. Pre-extracts batch/pack/mfg/expiry from each row,
	then tries progressively looser qty-rate-amount patterns against what
	remains. Skips obvious header / footer / totals lines.

	Even without a detected table header, this recovers batch and expiry
	columns on invoices like the MediCare sample — the key differentiator
	vs. the previous implementation which left those fields blank.
	"""
	items     = []
	skip_re   = re.compile(
		r"\b(?:total|sub\s*total|payable|tax|[csiu]?gst|vat|cess|discount|advance|balance|"
		r"hsn\s*/?\s*sac|taxable\s+value|round(?:ing|\s*off)?|"
		r"invoice|bill|address|contact|signature|phone|mobile|email|"
		r"bank\s+details|ifsc|acc\.?\s*number|branch|place\s+of\s+supply|"
		r"c\.?\s*person|thank|terms\s+and|authorised|customer\s+signature)\b",
		re.I,
	)
	for ln in lines:
		raw = ln["text"].strip()
		if len(raw) < 6:
			continue
		if skip_re.search(raw):
			continue

		# Pre-extract batch / pack / mfg / expiry so the numeric parsers
		# below see a clean "<name>  <qty> <rate> <amount>" layout.
		cleaned, meta = _extract_row_metadata(raw)

		def _enrich(row):
			if not row:
				return row
			for k in ("pack", "batch_no", "mfg_date", "expiry"):
				if not row.get(k) and meta.get(k):
					row[k] = meta[k]
			# If the row had an explicit qty+uom fragment (e.g. "10PKG"), that
			# qty is authoritative — override whatever the numeric regex
			# guessed from the trailing numbers (which are usually MRP+Rate
			# when a "10PKG" prefix is present).
			if meta.get("qty_hint") and meta["qty_hint"] > 0:
				new_qty = meta["qty_hint"]
				r = row.get("rate") or 0
				a = row.get("amount") or 0
				row["qty"] = new_qty
				# Re-derive amount from the new qty when we have a rate. If we
				# had 2 trailing numbers interpreted as (qty, rate), the
				# smaller one is almost certainly the trade rate.
				if r > 0:
					row["amount"] = round(new_qty * r, 2)
				elif a > 0:
					row["rate"] = round(a / new_qty, 4) if new_qty else r
			if meta.get("uom_hint") and not row.get("uom"):
				row["uom"] = meta["uom_hint"]
			return row

		# Try patterns in order of specificity against the CLEANED line.
		m = _PAT_SER_QRA.match(cleaned)
		if m:
			row = _enrich(_clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount")))
			if row: items.append(row); continue

		m = _PAT_QRA.match(cleaned)
		if m:
			row = _enrich(_clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount")))
			if row: items.append(row); continue

		m = _PAT_XEQ.match(cleaned)
		if m:
			row = _enrich(_clean_row(m.group("name"), m.group("qty"), m.group("rate"), m.group("amount") or ""))
			if row: items.append(row); continue

		m = _PAT_QR.match(cleaned)
		if m:
			# Could be (qty, rate) or (qty, amount). Prefer qty+rate if numbers
			# are small+small; treat as qty+amount if second number is >> first.
			n1 = flt(m.group("qty")); n2 = flt(m.group("rate"))
			if n1 > 0 and n2 > 0:
				if n2 >= n1 * 3:   # second number looks like a total
					row = _enrich(_clean_row(m.group("name"), n1, 0, n2))
				else:
					row = _enrich(_clean_row(m.group("name"), n1, n2, 0))
				if row: items.append(row); continue

		# Last resort — one trailing number as amount. Only accept when the
		# line clearly looks like "medicine name 123.45" (letters + one number).
		m = _PAT_AMT.match(cleaned)
		if m and re.search(r"[A-Za-z]{3,}", m.group("name")) and flt(m.group("amount")) > 1:
			row = _enrich(_clean_row(m.group("name"), 1, 0, m.group("amount")))
			if row: items.append(row); continue

		# Two trailing numbers that look like MRP + Rate (common on pharmacy
		# invoices where the invoice prints "...  MRP  Rate" at line-end with
		# no qty). Take the SECOND number (trade rate), set qty=1. Only accept
		# if a date or batch WAS detected earlier — otherwise this is too loose.
		if (meta["expiry"] or meta["batch_no"]) and not m:
			nums = re.findall(rf"({_NUM})\s*$", cleaned)
			trailing = re.findall(_NUM, cleaned)
			if len(trailing) >= 2:
				r_val = flt(trailing[-1])
				if r_val > 0:
					name_part = cleaned[:cleaned.rfind(trailing[-1])].strip()
					# Drop the second-to-last number from the name tail
					name_part = re.sub(rf"{_NUM}\s*$", "", name_part).strip(" .,|")
					row = _enrich(_clean_row(name_part, 1, r_val, 0))
					if row: items.append(row); continue

	return items


# --------------------------------------------------------------------------- #
# Header parsing                                                              #
# --------------------------------------------------------------------------- #


# Primary pattern: keyword (invoice/inv/bill) + explicit (no/number/#) tag,
# then the invoice number. Allows single-char invoice nos like "27". Requiring
# the no/number/# tag is what prevents "Invoice Date 13-Dec-2024" from
# capturing "Date" as the invoice number.
_INV_NO_RE = re.compile(
	r"(?:invoice|inv\.?|bill)\s*(?:no\.?|number|#)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9/\-]*)",
	re.I,
)
# Loose fallback for layouts without "No." (e.g. "Invoice 2024-ABC-001").
# Requires either digit-first or ≥2 uppercase letters — avoids capturing an
# adjacent English word like "Date".
_INV_NO_RE_LOOSE = re.compile(
	r"(?:invoice|inv\.?|bill)\s+(\d[A-Z0-9/\-]*|[A-Z]{2,}[\-/][A-Z0-9][A-Z0-9/\-]*)",
	re.I,
)
_GRAND_TOTAL_RE = re.compile(
	r"(?:grand\s*total|net\s*total|net\s*amount|net\s*payable|total\s*payable|total\s*amount|invoice\s*total|bill\s*total)\s*[:\-]?\s*(?:rs\.?|pkr|₨|₹|inr)?\s*([\d,]+(?:\.\d+)?)",
	re.I,
)
# Fallback: when no "grand/net/payable total" keyword is found, scan each
# line containing "total" (excluding "total in words" / "total tax in words")
# and pick the largest decimal amount. Works for invoices that just say
# "Total   245.00   ₹ 2,469.60".
_LINE_TOTAL_SKIP_RE = re.compile(r"total\s+(?:in\s+words|tax\s+in\s+words)", re.I)
_DECIMAL_AMT_RE     = re.compile(r"[\d,]+\.\d{2}")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\-\s]{8,14}\d)")

_DATE_DMY   = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b")
_DATE_YMD   = re.compile(r"\b(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\b")
_DATE_MONTH = re.compile(
	r"\b(\d{1,2})[\-\s/]*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-\s/]*(\d{2,4})\b",
	re.I,
)
# Month-word + year with NO day — pharmacy labels often print just "Dec 2026"
# or "12/2026" for expiry. Day defaults to 01 so <input type="date"> accepts it.
_DATE_MONTH_YEAR = re.compile(
	r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-\s/,.]*(\d{2,4})\b",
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
	# Month-word + year fallback (e.g. "Dec 2026" on a pharmacy label).
	m = _DATE_MONTH_YEAR.search(text)
	if m:
		mo = _MONTHS[m.group(1).lower()[:3]]
		y  = int(m.group(2))
		if y < 100:
			y += 2000
		if 1 <= mo <= 12 and 1900 < y < 2100:
			return f"{y:04d}-{mo:02d}-01"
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
	m = _INV_NO_RE.search(full) or _INV_NO_RE_LOOSE.search(full)
	if m:
		invoice_no = m.group(1).strip().rstrip(".,")

	invoice_date = _find_date(full)

	grand_total = 0.0
	m = _GRAND_TOTAL_RE.search(full)
	if m:
		grand_total = _num(m.group(1))
	else:
		# Fallback: scan lines containing "total" (not "in words"), collect
		# every decimal amount, pick the largest. Handles invoices that just
		# print "Total  …  ₹ 2,469.60" without a qualifier.
		candidates = []
		for line in full.split("\n"):
			low = line.lower()
			if "total" not in low or _LINE_TOTAL_SKIP_RE.search(low):
				continue
			for am in _DECIMAL_AMT_RE.finditer(line):
				candidates.append(_num(am.group(0)))
		if candidates:
			grand_total = max(candidates)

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
	s = str(val).strip()
	# Indian pharmacy OCR frequently misreads the decimal point as a comma on
	# small fonts — "80.00" comes out as "80,00". A standalone ",XX" at the
	# end of a run of digits is almost certainly a mis-OCR'd decimal; longer
	# ",XXX" is a real thousands separator and left alone.
	s = re.sub(r"(?<=\d),(\d{2})(?!\d)", r".\1", s)
	s = s.replace(",", "").replace(" ", "")
	m = re.search(r"-?\d+(?:\.\d+)?", s)
	if not m:
		return 0.0
	try:
		return float(m.group(0))
	except ValueError:
		return 0.0


def _fmt_year_month(y, mo):
	"""Normalise to YYYY-MM-01 for month-only inputs. Raises on out-of-range."""
	if y < 100:
		y += 2000
	if not (1 <= mo <= 12 and 1900 < y < 2100):
		raise ValueError("date out of range")
	return f"{y:04d}-{mo:02d}-01"


def _fmt_dmy(d, mo, y):
	"""Normalise to YYYY-MM-DD. Raises on out-of-range."""
	if y < 100:
		y += 2000
	if not (1 <= d <= 31 and 1 <= mo <= 12 and 1900 < y < 2100):
		raise ValueError("date out of range")
	return f"{y:04d}-{mo:02d}-{d:02d}"


# Ordered from most-specific to most-permissive. Each entry is (pattern, fmt),
# where fmt(m) returns an ISO date string or raises on invalid ranges.
# Day defaults to 01 for month-only inputs (e.g. "Dec 2026" → 2026-12-01) so
# the <input type="date"> on the Review step accepts the value; browsers in
# en-PK/en-GB locale render it as 01/12/2026.
_DATE_PATTERNS = [
	# Full ISO: 2026-12-15
	(re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"),
	 lambda m: _fmt_dmy(int(m.group(3)), int(m.group(2)), int(m.group(1)))),
	# DD/MM/YYYY or DD-MM-YYYY
	(re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$"),
	 lambda m: _fmt_dmy(int(m.group(1)), int(m.group(2)), int(m.group(3)))),
	# D-Mon-YYYY (e.g. "15-Dec-2026", "15 Dec 26")
	(re.compile(r"^(\d{1,2})[\-\s/]+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-\s/]+(\d{2,4})$", re.I),
	 lambda m: _fmt_dmy(int(m.group(1)), _MONTHS[m.group(2).lower()[:3]], int(m.group(3)))),
	# Mon-YYYY (e.g. "Dec 2026", "December-26") — day defaults to 01
	(re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-\s/,.]+(\d{2,4})$", re.I),
	 lambda m: _fmt_year_month(int(m.group(2)), _MONTHS[m.group(1).lower()[:3]])),
	# YYYY-MM → day defaults to 01
	(re.compile(r"^(\d{4})-(\d{1,2})$"),
	 lambda m: _fmt_year_month(int(m.group(1)), int(m.group(2)))),
	# MM/YYYY or MM-YYYY → day defaults to 01
	(re.compile(r"^(\d{1,2})[/-](\d{4})$"),
	 lambda m: _fmt_year_month(int(m.group(2)), int(m.group(1)))),
	# MM/YY or MM-YY → day defaults to 01, year += 2000
	(re.compile(r"^(\d{1,2})[/-](\d{2})$"),
	 lambda m: _fmt_year_month(int(m.group(2)), int(m.group(1)))),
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
def preview_file(file_url):
	"""
	Return a base64-encoded PNG data URL for the uploaded file so the OCR
	wizard can render a PDF the same way it renders an image preview. For
	native image uploads we just re-encode the original bytes; PDFs go
	through the same ``pdf2image`` path used by extraction so what the user
	sees is what Tesseract will see.
	"""
	import base64
	data, mime = _coerce_image_bytes(file_url)
	return {
		"data_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
		"mime":     mime,
	}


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
	hdr_start, hdr_idx, cols = _find_header_row(lines, kw_map)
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
	# chips for the drag-drop mapping UI. When no header was located, fall
	# back to surfacing *candidate* header words from the first ~40 lines
	# so the teach panel always has something the user can map + remember.
	payload["header_words"] = []
	payload["header_line_idx"] = hdr_idx
	# Core/global/supplier keyword sets — computed once, used by both the
	# detected-header branch and the candidate branch below so the UI can
	# tell users which of their mappings fired on this invoice.
	core_set     = set(HEADER_KEYWORDS.keys())
	global_set   = set(_get_custom_keywords().keys())
	supplier_set = set()
	if resolved_supplier:
		try:
			sup_raw = frappe.db.get_value("Supplier", resolved_supplier, "ocr_column_overrides") or ""
			for line in sup_raw.splitlines():
				m = re.match(r"^\s*(.+?)\s*[:=]\s*([a-z_]+)\s*$", line, re.I)
				if not m:
					continue
				for tok in re.split(r"[,;|]", m.group(1)):
					t = _norm_header_token(tok)
					if t:
						supplier_set.add(t)
		except Exception:
			pass

	if hdr_idx is not None and hdr_idx < len(lines):
		# A detected header can span 1–3 consecutive OCR lines (wrapped titles
		# like "Qty\n(loose)" or "Billed\nQty"). Emit chips for every word in
		# the full span so the Review panel shows ALL extracted headers — not
		# just the last line the parser merged on — giving the user something
		# to drag-map for the columns the keyword table missed.
		span_start = hdr_start if hdr_start is not None else hdr_idx
		seen_span_tokens = set()
		for line in lines[span_start : hdr_idx + 1]:
			for w in line["words"]:
				txt = (w.get("text") or "").strip()
				if len(txt) < 2:
					continue
				matched_field, matched_tok = _lookup_header_field(txt, kw_map)
				# Dedup within the span by normalised token so wrapped halves
				# of one title ("Pack"/"Size" both → "pack") render as one chip.
				dedup_key = _norm_header_token(txt)
				if dedup_key in seen_span_tokens:
					continue
				seen_span_tokens.add(dedup_key)
				source = None
				if matched_field:
					if   matched_tok in supplier_set: source = "supplier"
					elif matched_tok in global_set:   source = "global"
					elif matched_tok in core_set:     source = "core"
					else:                             source = "unknown"
				payload["header_words"].append({
					"text":           txt,
					"left":           int(w["left"]),
					"top":            int(w["top"]),
					"width":          int(w["width"]),
					"height":         int(w["height"]),
					"matched_field":  matched_field,
					"matched_source": source,
				})
	else:
		# No header row detected. Walk the first ~40 lines looking for
		# words that LOOK like column headers — short (≤15 chars), mostly
		# letters, appearing in rows that contain several short tokens (a
		# typical header layout: "Item  Pack  Batch  Exp  Qty  Rate").
		# Skip obvious invoice-header / address noise so the teach panel
		# isn't flooded with irrelevant chips.
		noise_re = re.compile(
			r"^(?:invoice|bill|date|address|contact|phone|mobile|email|gstin|"
			r"supply|place|branch|ifsc|bank|c\.?person|m/s|total|tax|cgst|sgst|"
			r"igst|hsn|sac|signature|thanks|terms|authorised|customer|"
			r"original|copy|recipient|wholesale|pharmacy|medicare)$",
			re.I,
		)
		candidate_tokens = set()
		for ln in lines[:40]:
			words = ln.get("words") or []
			if len(words) < 3:
				continue
			# Count how many words on this line are short + mostly letters.
			short_text_words = [
				w for w in words
				if 2 <= len(w.get("text") or "") <= 15
				and sum(c.isalpha() for c in w.get("text", "")) >= max(1, len(w.get("text", "")) - 2)
			]
			if len(short_text_words) < 3:
				continue
			for w in short_text_words:
				txt = (w.get("text") or "").strip(" .,:;|[](){}")
				if len(txt) < 2:
					continue
				if noise_re.match(txt):
					continue
				tok = _norm_header_token(txt)
				if not tok or tok in candidate_tokens:
					continue
				matched_field, matched_tok = _lookup_header_field(txt, kw_map)
				source = "candidate"
				if matched_field:
					if   matched_tok in supplier_set: source = "supplier"
					elif matched_tok in global_set:   source = "global"
					elif matched_tok in core_set:     source = "core"
				candidate_tokens.add(tok)
				payload["header_words"].append({
					"text":          txt,
					"left":          int(w["left"]),
					"top":           int(w["top"]),
					"width":         int(w["width"]),
					"height":        int(w["height"]),
					"matched_field": matched_field,
					"matched_source": source,
				})
			if len(payload["header_words"]) >= 24:
				break  # don't drown the teach panel in options

	# Diagnostic flags for the mapping panel so users can see WHY their
	# teaching did or didn't help.
	payload["header_detected"] = hdr_idx is not None
	payload["header_matched_fields"] = sorted({w["matched_field"] for w in payload["header_words"] if w.get("matched_field")})
	payload["header_matched_supplier"]  = any(w.get("matched_source") == "supplier" for w in payload["header_words"])
	payload["header_matched_global"]    = any(w.get("matched_source") == "global"   for w in payload["header_words"])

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

	# For Purchase Invoice, if any item line is a stock-item we must set the
	# warehouse per line — otherwise ERPNext's validate_warehouse_mandatory
	# rejects the insert whenever update_stock is on (either explicitly here
	# or defaulted by Buying/Stock Settings or company config). Rather than
	# second-guess that cascade, default update_stock=1 (scanning a received
	# invoice almost always means the goods landed) and set a warehouse on
	# every stock-item line below.
	has_stock_item = any(
		frappe.get_cached_value("Item", it["item_code"], "is_stock_item")
		for it in resolved
	)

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
		if warehouse:
			doc.set_warehouse = warehouse
	else:
		doc = frappe.new_doc("Purchase Invoice")
		doc.supplier     = supplier
		doc.company      = company
		doc.posting_date = posting_date
		if invoice_no:
			doc.bill_no   = invoice_no
			doc.bill_date = posting_date
		doc.remarks = remarks
		# When any item is a stock item we want stock to update at submit —
		# that's the whole point of scanning the invoice (receive goods +
		# book payable in one shot). Without update_stock=1 the PI books
		# the payable but doesn't move inventory, which is almost never what
		# the user wants when they're scanning a delivery.
		if has_stock_item and warehouse:
			doc.update_stock = 1
			doc.set_warehouse = warehouse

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
		# Every doctype gets a warehouse on stock-item lines:
		#   PO & PR — always required by ERPNext for stock items.
		#   PI      — required when update_stock=1 (which we enable above
		#             whenever a warehouse is available + any stock item
		#             is present).
		if warehouse and item_doc.is_stock_item:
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


# "Core" canonical fields. These have special-cased parsing heuristics
# (column slicing, qty×rate=amount inference, date normalisation, etc.) and
# remain valid even if a customiser removes them from the child doctype. Extra
# fields discovered from the current schema are added on top so the mapping
# panel reflects whatever's actually on Purchase Order/Receipt/Invoice Item.
_CORE_MAPPING_FIELDS = {
	"name", "pack", "batch_no", "expiry", "mfg_date",
	"qty", "uom", "rate", "discount_pct", "amount",
}

# Target child doctypes for OCR output. Union of these drives the field list
# when the wizard doesn't know which one the user is going to pick.
_TARGET_CHILD_DOCTYPES = (
	"Purchase Invoice Item",
	"Purchase Receipt Item",
	"Purchase Order Item",
)

# Fieldtypes that make sense as OCR targets (something a user could realistically
# map a column header to). Excludes Section Break / HTML / Button / Table etc.
_MAPPABLE_FIELDTYPES = {
	"Data", "Small Text", "Text", "Long Text",
	"Int", "Float", "Currency", "Percent",
	"Date", "Datetime",
	"Link", "Dynamic Link",
	"Read Only",  # kept because some templates mark derived fields read-only
	"Select",
}

# Internal fieldnames we never expose as OCR mapping targets, even if present.
_SKIP_FIELDNAMES = {
	"name", "owner", "creation", "modified", "modified_by",
	"docstatus", "idx", "parent", "parentfield", "parenttype",
	"_user_tags", "_comments", "_assign", "_liked_by",
}

# Friendly labels for core fields so the panel reads nicely even when the
# target doctype is missing one of them (e.g., "pack" doesn't exist on
# Purchase Order Item but is still a useful mapping bucket).
_CORE_FIELD_LABELS = {
	"name":         "Item Name",
	"pack":         "Pack / Size",
	"batch_no":     "Batch No.",
	"expiry":       "Expiry",
	"mfg_date":     "Mfg. Date",
	"qty":          "Qty",
	"uom":          "UOM",
	"rate":         "Rate",
	"discount_pct": "Discount %",
	"amount":       "Amount",
}


def _child_doctypes_for(parent_doctype=""):
	"""
	Resolve the set of child doctypes we introspect. If the caller passes
	a parent (e.g., "Purchase Invoice"), use just its items child table;
	otherwise union all three Purchase-* Item doctypes.
	"""
	if parent_doctype:
		return (f"{parent_doctype} Item",)
	return _TARGET_CHILD_DOCTYPES


def _introspect_target_fields(parent_doctype=""):
	"""
	Read DocField for the resolved child doctype(s) and return a dict
	{fieldname: {"label": ..., "fieldtype": ..., "source": "schema"}}.

	Cached per (parent_doctype) in frappe.cache for 5 minutes — invalidated
	whenever the server restarts or a user-facing rebuild runs. Cheap to
	recompute but we hit it on every panel open.
	"""
	cache_key = f"ocr_target_fields::{parent_doctype or 'ALL'}"
	try:
		cached = frappe.cache().get_value(cache_key)
		if cached:
			import json as _json
			return _json.loads(cached) if isinstance(cached, (str, bytes)) else cached
	except Exception:
		pass

	# Pull the fieldnames of every Custom Field attached to the target
	# doctype(s). These are user-added fields — always expose them so the
	# user doesn't need to also tick "In List View" to make them mappable.
	custom_field_names = set()
	for dt in _child_doctypes_for(parent_doctype):
		try:
			rows = frappe.get_all("Custom Field", filters={"dt": dt},
			                      pluck="fieldname") or []
			custom_field_names.update(f for f in rows if f)
		except Exception:
			pass

	discovered = {}
	for dt in _child_doctypes_for(parent_doctype):
		try:
			meta = frappe.get_meta(dt)
		except Exception:
			continue
		for df in meta.fields or []:
			fn = (df.fieldname or "").strip()
			if not fn or fn in _SKIP_FIELDNAMES:
				continue
			if df.fieldtype not in _MAPPABLE_FIELDTYPES:
				continue
			# Always expose:
			#   - core OCR fields (have special parsing heuristics)
			#   - custom fields (user explicitly added them to this form)
			# Otherwise, only expose fields that actually show up on the
			# purchase form's child grid (in_list_view) and are editable.
			is_core   = fn in _CORE_MAPPING_FIELDS
			is_custom = fn in custom_field_names
			if not (is_core or is_custom):
				if not df.in_list_view:
					continue
				if df.read_only or df.hidden:
					continue
			if fn not in discovered:
				discovered[fn] = {
					"label":     (df.label or fn),
					"fieldtype": df.fieldtype,
					"source":    "custom" if is_custom else "schema",
				}

	try:
		import json as _json
		frappe.cache().set_value(cache_key, _json.dumps(discovered), expires_in_sec=300)
	except Exception:
		pass
	return discovered


def _target_fields_merged(parent_doctype=""):
	"""
	Build the canonical ordered list of fields the OCR mapping panel exposes.

	Starts with the "core" fields (always present, in parsing-friendly order),
	then appends anything else discovered from the target child doctype(s).
	"""
	discovered = _introspect_target_fields(parent_doctype)
	out = []
	seen = set()
	# Core first, in a deterministic order that mirrors the invoice layout
	core_order = ("name", "pack", "batch_no", "expiry", "mfg_date",
	              "qty", "uom", "rate", "discount_pct", "amount")
	for fn in core_order:
		info = discovered.get(fn) or {}
		out.append({
			"fieldname": fn,
			"label":     info.get("label") or _CORE_FIELD_LABELS.get(fn, fn),
			"fieldtype": info.get("fieldtype") or "",
			"source":    "core",
		})
		seen.add(fn)
	# Extras discovered on the schema, in DocField order (stable per doctype)
	for fn, info in discovered.items():
		if fn in seen:
			continue
		out.append({"fieldname": fn, **info})
		seen.add(fn)
	return out


def _valid_mapping_fields(parent_doctype=""):
	"""Set of fieldnames the mapping-save endpoints will accept."""
	return _CORE_MAPPING_FIELDS | set(_introspect_target_fields(parent_doctype).keys())


@frappe.whitelist()
def get_target_fields(parent_doctype=""):
	"""Panel fetches this to know which drop zones to render."""
	return {
		"parent_doctype": parent_doctype or "",
		"fields":         _target_fields_merged(parent_doctype),
	}


@frappe.whitelist()
def invalidate_target_field_cache():
	"""
	Manual cache-bust endpoint — exposed to the UI in case automatic
	invalidation misses an edge case.
	"""
	_bust_target_field_cache()
	return {"ok": True}


def _bust_target_field_cache():
	parents = [""] + list(_TARGET_CHILD_DOCTYPES)
	# Also include the parent doctypes (what the UI passes in) — cache keys
	# are built from `parent_doctype or 'ALL'`, so the parent-labelled keys
	# also need to go.
	parents.extend([p.replace(" Item", "") for p in _TARGET_CHILD_DOCTYPES])
	for dt in parents:
		try:
			frappe.cache().delete_value(f"ocr_target_fields::{dt or 'ALL'}")
		except Exception:
			pass


def on_schema_change(doc, method=None):
	"""
	doc_event handler wired in hooks.py. Fires when a Custom Field,
	Property Setter, or DocField tied to a Purchase Item child doctype is
	changed. Only busts the cache — the next panel open re-reads the meta.
	"""
	try:
		dt = getattr(doc, "dt", None) or getattr(doc, "doc_type", None) or getattr(doc, "parent", None)
		if dt in _TARGET_CHILD_DOCTYPES:
			_bust_target_field_cache()
	except Exception:
		# Never let this hook break a schema write
		pass


def _parse_mapping_lines(raw):
	"""Return [(synonym, field), …] parsed from a multi-line 'syn = field' string."""
	out = []
	valid = _valid_mapping_fields()  # union across all target doctypes
	for line in (raw or "").splitlines():
		line = line.strip()
		if not line or line.startswith("#") or "=" not in line:
			continue
		m = re.match(r"^\s*(.+?)\s*[:=]\s*([a-z_]+)\s*$", line, re.I)
		if not m:
			continue
		field = m.group(2).strip().lower()
		if field not in valid:
			continue
		for tok in re.split(r"[,;|]", m.group(1)):
			syn = tok.strip()
			if syn:
				out.append((syn, field))
	return out


def _serialise_mapping_lines(pairs):
	"""Inverse of _parse_mapping_lines — join unique (syn, field) tuples into a string."""
	seen = set()
	lines = []
	for syn, field in pairs:
		key = (syn.lower(), field)
		if key in seen:
			continue
		seen.add(key)
		lines.append(f"{syn} = {field}")
	return "\n".join(lines)


def _write_global_mappings(pairs):
	s = frappe.get_single("Pharmacy Settings")
	s.ocr_column_keywords = _serialise_mapping_lines(pairs)
	s.flags.ignore_permissions = True
	s.save()
	frappe.db.commit()
	try:
		frappe.cache().delete_value("ocr_column_keywords_merged")
	except Exception:
		pass


def _write_supplier_mappings(supplier_name, pairs):
	if not supplier_name:
		return
	frappe.db.set_value("Supplier", supplier_name, "ocr_column_overrides",
	                    _serialise_mapping_lines(pairs))
	frappe.db.commit()
	try:
		frappe.cache().delete_value("ocr_column_keywords_merged")
	except Exception:
		pass


@frappe.whitelist()
def list_mappings(supplier="", parent_doctype=""):
	"""
	Return the current synonym→field mappings and the schema-derived target
	fields the Teach panel should render as drop zones. Bundling both into
	one response saves the UI an extra round-trip.
	"""
	s = _settings()
	global_raw = (s and (getattr(s, "ocr_column_keywords", "") or "")) or ""
	global_pairs = _parse_mapping_lines(global_raw)

	supplier_pairs = []
	resolved = ""
	if supplier and frappe.db.exists("Supplier", supplier):
		resolved = supplier
		sup_raw = frappe.db.get_value("Supplier", supplier, "ocr_column_overrides") or ""
		supplier_pairs = _parse_mapping_lines(sup_raw)

	def _to_dicts(pairs):
		return [{"synonym": s, "field": f} for s, f in pairs]

	return {
		"global":            _to_dicts(global_pairs),
		"supplier":          _to_dicts(supplier_pairs),
		"resolved_supplier": resolved,
		"target_fields":     _target_fields_merged(parent_doctype),
	}


@frappe.whitelist()
def save_mappings_batch(mappings, file_url, supplier="", parent_doctype=""):
	"""
	Save a batch of {synonym, field} rules in one atomic operation, then
	re-extract. Scope rule: per-supplier when a Supplier was resolved for this
	invoice, otherwise global. (Prevents the global list from accumulating
	supplier-specific quirks.)

	`parent_doctype` (e.g., "Purchase Invoice") narrows the valid-fields set
	to that wizard target. Falls back to the union across all three Purchase
	Item child tables when omitted.
	"""
	if isinstance(mappings, str):
		mappings = frappe.parse_json(mappings) or []
	if not isinstance(mappings, list) or not mappings:
		frappe.throw(_("No mappings provided"))

	valid = _valid_mapping_fields(parent_doctype)
	cleaned = []
	for m in mappings:
		syn   = str((m or {}).get("synonym", "")).strip()
		field = str((m or {}).get("field", "")).strip().lower()
		if not syn or field not in valid:
			continue
		cleaned.append((syn, field))
	if not cleaned:
		frappe.throw(_("No valid mappings in batch"))

	use_supplier = bool(supplier and frappe.db.exists("Supplier", supplier))
	if use_supplier:
		existing_raw = frappe.db.get_value("Supplier", supplier, "ocr_column_overrides") or ""
		combined = _parse_mapping_lines(existing_raw) + cleaned
		_write_supplier_mappings(supplier, combined)
	else:
		s = frappe.get_single("Pharmacy Settings")
		existing_raw = s.ocr_column_keywords or ""
		combined = _parse_mapping_lines(existing_raw) + cleaned
		_write_global_mappings(combined)

	try:
		frappe.cache().delete_value(_ocr_cache_key(file_url))
	except Exception:
		pass

	payload = extract_from_file(file_url, force_refresh=1)
	payload["mapping_scope"] = "supplier" if use_supplier else "global"
	payload["mappings_applied"] = len(cleaned)
	return payload


@frappe.whitelist()
def remove_mapping(synonym, field, supplier="", scope=""):
	"""
	Remove a specific (synonym, field) pair from the specified scope.

	`scope` is 'supplier' or 'global' — the UI passes the one it displayed on
	the removed tag. If scope is blank, fall back to legacy behaviour: supplier
	first (if resolved), else global.
	"""
	synonym = (synonym or "").strip().lower()
	field   = (field or "").strip().lower()
	scope   = (scope or "").strip().lower()
	if not synonym or field not in _valid_mapping_fields():
		frappe.throw(_("Invalid synonym or field"))

	def _drop(pairs):
		return [(s, f) for (s, f) in pairs if not (s.lower() == synonym and f == field)]

	def _remove_from_supplier():
		if not (supplier and frappe.db.exists("Supplier", supplier)):
			return False
		raw = frappe.db.get_value("Supplier", supplier, "ocr_column_overrides") or ""
		pairs = _parse_mapping_lines(raw)
		new_pairs = _drop(pairs)
		if len(new_pairs) == len(pairs):
			return False
		_write_supplier_mappings(supplier, new_pairs)
		return True

	def _remove_from_global():
		s = frappe.get_single("Pharmacy Settings")
		pairs = _parse_mapping_lines(s.ocr_column_keywords or "")
		new_pairs = _drop(pairs)
		if len(new_pairs) == len(pairs):
			return False
		_write_global_mappings(new_pairs)
		return True

	removed_from = None
	if scope == "supplier" and _remove_from_supplier():
		removed_from = "supplier"
	elif scope == "global" and _remove_from_global():
		removed_from = "global"
	elif not scope:
		if _remove_from_supplier():
			removed_from = "supplier"
		elif _remove_from_global():
			removed_from = "global"

	return {
		"removed_from": removed_from,
		**list_mappings(supplier=supplier),
	}


@frappe.whitelist()
def add_mapping_and_reparse(synonym, field, file_url, supplier=""):
	"""
	Legacy single-mapping entry point. Retained for backward compatibility —
	new UI code should call save_mappings_batch.
	"""
	return save_mappings_batch(
		mappings=[{"synonym": synonym, "field": field}],
		file_url=file_url,
		supplier=supplier,
	)


@frappe.whitelist()
def quick_create_item(item_name, uom="", rate=0, manufacturer=""):
	"""Backward-compatible one-click create — delegates to create_item_full."""
	return create_item_full(
		item_name=item_name, uom=uom, rate=rate, manufacturer=manufacturer,
		pack="", has_batch_no=0, batch_no="", expiry="", mfg_date="",
	)


@frappe.whitelist()
def create_item_full(
	item_name,
	pack="",
	uom="",
	rate=0,
	manufacturer="",
	has_batch_no=0,
	batch_no="",
	expiry="",
	mfg_date="",
):
	"""
	Create an Item with the full pharmacy-relevant field set and optionally
	a Batch record in one call. Used by the OCR Review step's per-row
	"Create Item" button so a scanned medicine can be added to the catalog
	without leaving the wizard.

	Returns {item_code, item_name, batch_id, created, batch_created}.
	"""
	from frappe.utils import cint
	item_name = (item_name or "").strip()
	if not item_name:
		frappe.throw(_("Item name is required"))

	has_batch_no = cint(has_batch_no)
	batch_no     = (batch_no or "").strip()
	expiry       = _norm_date(expiry)
	mfg_date     = _norm_date(mfg_date)
	manufacturer = (manufacturer or "").strip()
	pack         = (pack or "").strip()
	uom          = (uom or "").strip() or "Nos"
	if not frappe.db.exists("UOM", uom):
		uom = "Nos"

	# Stable code derived from the name — slugify, cap to 120 chars, fall back
	# to a random hash if the name is all punctuation.
	code = re.sub(r"[^A-Za-z0-9]+", "-", item_name).strip("-")[:120] or frappe.generate_hash(length=8)

	created = False
	batch_created = False
	batch_name = ""

	if frappe.db.exists("Item", code):
		item_code = code
		# Flip batch tracking on if the user asked for it but the item was
		# previously created without. New batches on an item that didn't have
		# has_batch_no=1 can't be inserted, so we need to enable it.
		if has_batch_no:
			cur = frappe.db.get_value("Item", code, ["has_batch_no", "create_new_batch"], as_dict=True) or {}
			updates = {}
			if not cint(cur.get("has_batch_no")):
				updates["has_batch_no"] = 1
			if not cint(cur.get("create_new_batch")):
				updates["create_new_batch"] = 1
			if updates:
				frappe.db.set_value("Item", code, updates)
	else:
		doc = frappe.new_doc("Item")
		doc.item_code     = code
		doc.item_name     = item_name
		doc.item_group    = frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
		doc.stock_uom     = uom
		doc.is_medicine   = 1
		doc.is_stock_item = 1
		doc.last_purchase_rate = flt(rate or 0)
		doc.standard_rate      = flt(rate or 0)
		if pack and hasattr(doc, "pack_size"):
			doc.pack_size = pack
		# ERPNext's Item uses a single description field; stuff the pack there
		# too so printed invoices retain it.
		if pack:
			doc.description = (doc.description or item_name) + f" · Pack: {pack}"
		if manufacturer and frappe.db.exists("Manufacturer", manufacturer):
			doc.manufacturer = manufacturer
		if has_batch_no:
			doc.has_batch_no    = 1
			doc.create_new_batch = 1
		doc.flags.ignore_permissions = True
		doc.flags.ignore_mandatory   = True
		doc.insert()
		item_code = doc.name
		created = True

	# Batch creation is only meaningful when the item tracks batches.
	if has_batch_no and batch_no:
		existing_batch = frappe.db.get_value("Batch", {"batch_id": batch_no, "item": item_code}, "name")
		if existing_batch:
			batch_name = existing_batch
		else:
			b = frappe.new_doc("Batch")
			b.item     = item_code
			b.batch_id = batch_no
			if expiry:
				b.expiry_date = expiry
			if mfg_date:
				b.manufacturing_date = mfg_date
			b.flags.ignore_permissions = True
			b.insert()
			batch_name = b.name
			batch_created = True

	frappe.db.commit()
	return {
		"item_code":      item_code,
		"item_name":      item_name,
		"uom":            uom,
		"batch_id":       batch_name,
		"created":        created,
		"batch_created":  batch_created,
		"has_batch_no":   bool(has_batch_no),
	}


@frappe.whitelist()
def list_manufacturers(search="", limit=20):
	"""Autocomplete feed for the Create Item dialog's Manufacturer field."""
	from frappe.utils import cint
	search = (search or "").strip()
	limit = min(max(cint(limit) or 20, 1), 50)
	filters = {}
	if search:
		filters = [["name", "like", f"%{search}%"]]
	try:
		rows = frappe.get_all("Manufacturer", filters=filters, fields=["name"], limit=limit, order_by="name asc")
	except Exception:
		rows = []
	return {"manufacturers": [r["name"] for r in rows]}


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

