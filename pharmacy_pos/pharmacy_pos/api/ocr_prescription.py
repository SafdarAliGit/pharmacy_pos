"""
Prescription OCR — extract patient name, physician info and medicines from a
scanned image or PDF of a prescription, so cashiers can one-shot populate the
POS cart instead of typing each line.

Pipeline:
    file → image bytes (via ocr_common.coerce_image_bytes)
    engine selection (ocr_common.get_pos_ocr_engine_mode):
        "Always Vision"    → ai_rectifier.rx_vision_extract (skip OCR)
        "Always Tesseract" → local rules only
        "Auto" (default)   → Tesseract first; escalate to Vision when
                             (items < 2) OR (avg conf < 55) AND vision available
    normalise → match catalog items with strength-aware re-rank
    return {patient_*, doctor_*, items[], engine_used, raw_text, ocr_confidence}

All heavy image / dependency / install plumbing is shared with Purchase OCR
via ocr_common — this module only owns the prescription-specific parsing,
the engine-selection logic, and a thin catalog-match wrapper that boosts
strength-aware candidates on top of ocr_purchase.match_catalog_items.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from pharmacy_pos.pharmacy_pos.api import ocr_common
from pharmacy_pos.pharmacy_pos.api import ocr_purchase
from pharmacy_pos.pharmacy_pos.api import ai_rectifier


# --------------------------------------------------------------------------- #
# Config probe                                                                #
# --------------------------------------------------------------------------- #


# Thin whitelisted wrappers — the Prescription wizard calls `preview_file` /
# `find_existing_file` under this module's namespace, so route them to the
# shared implementations in ocr_common.
@frappe.whitelist()
def preview_file(file_url):
	return ocr_common.preview_file(file_url)


@frappe.whitelist()
def find_existing_file(content_hash):
	return ocr_common.find_existing_file(content_hash)


@frappe.whitelist()
def get_pos_ocr_config():
	"""Lightweight probe for the Prescription OCR wizard."""
	info = ocr_common.ocr_engine_info()
	info["enabled"]     = ocr_common.is_pos_ocr_enabled()
	info["engine_mode"] = ocr_common.get_pos_ocr_engine_mode()
	# Vision capability from AI rectifier
	try:
		ai = ai_rectifier.ai_status()
		info["ai_enabled"]        = bool(ai.get("enabled"))
		info["ai_backend"]        = ai.get("backend") or ""
		info["ai_model"]          = ai.get("model") or ""
		info["ai_vision_capable"] = bool(ai.get("vision_capable"))
	except Exception:
		info["ai_enabled"] = False
		info["ai_backend"] = ""
		info["ai_model"]   = ""
		info["ai_vision_capable"] = False
	return info


# --------------------------------------------------------------------------- #
# Dose / duration / strength parsers (used when the Tesseract branch runs)    #
# --------------------------------------------------------------------------- #


# Frequency shorthand, matched after removing punctuation/spaces.
_FREQ_SHORTHAND = {
	"od":      1, "qd":      1, "oncedaily":  1, "once":    1,
	"bd":      2, "bid":     2, "twicedaily": 2, "twice":   2,
	"tds":     3, "tid":     3, "thricedaily":3, "thrice":  3, "ter":   3,
	"qid":     4, "qds":     4, "fourtimes":  4,
	"5timesdaily": 5,
	"hs":      1, "nocte":   1, "atnight":    1,
	"mane":    1, "morning": 1,
	"stat":    1, "sos":     0, "prn":        0,
}

# "every N hours" → 24/N
_EVERY_N_HOURS_RE = re.compile(r"every\s*(\d+)\s*(?:h|hr|hrs|hours?)\b", re.I)
# "1+0+1" / "1-0-1" / "1/0/1"
_PLUS_PATTERN_RE  = re.compile(r"\b(\d+)[\s]*[+\-/][\s]*(\d+)[\s]*[+\-/][\s]*(\d+)(?:[\s]*[+\-/][\s]*(\d+))?\b")
# Duration: "5 days", "1 week", "2 weeks", "1 month"
_DURATION_RE = re.compile(
	r"(?:for\s+)?(\d+)\s*(day|days|d|week|weeks|wk|wks|month|months|mo|mos)\b",
	re.I,
)
# Strength: "500mg", "10ml", "5%", "0.5mg", "1 g"
_STRENGTH_RE = re.compile(
	r"(\d+(?:\.\d+)?)\s*(mg|mcg|µg|ug|g\b|ml|iu|%|units?)\b",
	re.I,
)
# Dosage form prefix patterns: "Tab", "Cap", "Syp", "Inj", "Oint", "Drops", "Susp"
_FORM_PATTERNS = [
	(re.compile(r"\b(?:tab|tablet|tabs|tablets)\b\.?", re.I),  "Tablet",    "Tab"),
	(re.compile(r"\b(?:cap|capsule|caps|capsules)\b\.?", re.I),"Capsule",   "Cap"),
	(re.compile(r"\b(?:syp|syr|syrup|syrups)\b\.?", re.I),     "Syrup",     "ml"),
	(re.compile(r"\b(?:susp|suspension)\b\.?", re.I),          "Suspension","ml"),
	(re.compile(r"\b(?:inj|injection|injections)\b\.?", re.I), "Injection", "Vial"),
	(re.compile(r"\b(?:oint|ointment)\b\.?", re.I),            "Ointment",  "Tube"),
	(re.compile(r"\b(?:cream)\b\.?", re.I),                    "Cream",     "Tube"),
	(re.compile(r"\b(?:drops|drop)\b\.?", re.I),               "Drops",     "Drop"),
	(re.compile(r"\b(?:inhaler|puffs?)\b\.?", re.I),           "Inhaler",   "Puff"),
	(re.compile(r"\b(?:supp|suppository)\b\.?", re.I),         "Suppository","Supp"),
]

# Explicit dispense qty: "#20", "Disp 20", "Dispense: 30", "Qty: 10", "Mitte 20"
_DISPENSE_RE = re.compile(
	r"(?:#|\bdisp\.?\s*(?:ense)?|\bqty\.?|\bmitte)[\s:]*(\d+)",
	re.I,
)


def _strip_punct(s):
	return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def parse_frequency(text):
	"""Return doses-per-day as an int. 0 means PRN / unknown."""
	t = (text or "").lower()
	# "every N hours" pattern first
	m = _EVERY_N_HOURS_RE.search(t)
	if m:
		n = int(m.group(1) or 0)
		if n > 0:
			return max(1, round(24 / n))
	# "1+0+1" pattern — slot-based, count non-zero slots
	m = _PLUS_PATTERN_RE.search(t)
	if m:
		slots = [cint(g) for g in m.groups() if g is not None]
		return sum(1 for s in slots if s > 0)
	# Shorthand keywords — match the longest key first
	compacted = _strip_punct(t)
	for key in sorted(_FREQ_SHORTHAND.keys(), key=len, reverse=True):
		if key in compacted:
			return _FREQ_SHORTHAND[key]
	return 0


def parse_duration_days(text):
	"""Return days of therapy as an int. 0 means unknown."""
	m = _DURATION_RE.search(text or "")
	if not m:
		return 0
	n    = cint(m.group(1))
	unit = m.group(2).lower()
	if unit.startswith("d"):
		return n
	if unit.startswith("w"):
		return n * 7
	if unit.startswith("m"):
		return n * 30
	return 0


def parse_strength(text):
	"""Return the first strength token as a normalised string, e.g. "500mg"."""
	m = _STRENGTH_RE.search(text or "")
	if not m:
		return ""
	num  = m.group(1).rstrip(".0") if "." in m.group(1) else m.group(1)
	unit = m.group(2).lower().replace("µg", "mcg").replace("ug", "mcg")
	return f"{num}{unit}".replace(" ", "")


def parse_form(text):
	"""Return (form_label, default_uom). Both blank if no match."""
	for rx, label, uom in _FORM_PATTERNS:
		if rx.search(text or ""):
			return label, uom
	return "", ""


def parse_dispense_qty(text):
	m = _DISPENSE_RE.search(text or "")
	return cint(m.group(1)) if m else 0


def compute_qty(freq_per_day, duration_days, units_per_dose=1):
	"""Rounded-up qty given frequency, duration and (optional) units per dose."""
	if freq_per_day <= 0 or duration_days <= 0:
		return 0
	total = freq_per_day * duration_days * max(1, units_per_dose)
	return int(total)


# --------------------------------------------------------------------------- #
# Patient / Doctor extraction                                                 #
# --------------------------------------------------------------------------- #


_PATIENT_LABELS = re.compile(
	r"\b(?:patient(?:\s*name)?|name|pt|mr\.|mrs\.|miss|ms\.)\s*[:\-]\s*([A-Z][A-Za-z\.\s]{2,60})",
	re.I,
)
_DOCTOR_LABELS = re.compile(
	r"\b(?:dr\.?|doctor|physician|prescriber|consultant)\s*[:\-]?\s*([A-Z][A-Za-z\.\s]{2,60})",
	re.I,
)
_PMDC_RE = re.compile(r"\b(?:pmdc|reg(?:n)?\.?\s*no\.?|license|mdcn)\s*[:\-]?\s*([A-Z0-9\-\/]+)", re.I)
_PHONE_RE = re.compile(r"(?:\+\d{1,3}[\s\-]?)?(?:0?3\d{2}[\s\-]?\d{7}|\d{3,4}[\s\-]?\d{6,8})")
_AGE_RE   = re.compile(r"\b(?:age|a/s)\s*[:\-]?\s*(\d{1,3}\s*(?:y|yr|yrs|year|years|m|mo|months?)?)", re.I)
_GENDER_RE = re.compile(r"\b(?:sex|gender)\s*[:\-]?\s*(m|f|male|female)\b", re.I)
_DATE_RE  = re.compile(r"\b(\d{1,2}[/\-\.]\d{1,2}[/\-\.]\d{2,4})\b")


def extract_patient_doctor(text):
	"""Best-effort label-based extraction. Doctor line is also recognised by
	a leading 'Dr.' even without a 'Doctor:' label."""
	t = text or ""

	def _clean(name):
		# Trim trailing labels that ran into the next field
		name = re.split(r"\s+(?:age|sex|gender|date|address|contact|phone)\b", name, flags=re.I)[0]
		return re.sub(r"\s{2,}", " ", name).strip(" .,:;-")

	patient = ""
	m = _PATIENT_LABELS.search(t)
	if m:
		patient = _clean(m.group(1))

	doctor = ""
	m = _DOCTOR_LABELS.search(t)
	if m:
		doctor = _clean(m.group(1))
	if not doctor:
		# Fallback — any line beginning with "Dr. Something"
		for line in t.splitlines():
			m2 = re.match(r"\s*dr\.?\s+([A-Z][A-Za-z\.\s]{2,60})", line, re.I)
			if m2:
				doctor = _clean(m2.group(1))
				break

	reg_no  = ""
	m = _PMDC_RE.search(t)
	if m:
		reg_no = m.group(1).strip()

	phone = ""
	m = _PHONE_RE.search(t)
	if m:
		phone = re.sub(r"[\s\-]", "", m.group(0))

	age = ""
	m = _AGE_RE.search(t)
	if m:
		age = m.group(1).strip()

	gender = ""
	m = _GENDER_RE.search(t)
	if m:
		raw = m.group(1).strip().lower()
		gender = "M" if raw.startswith("m") else "F"

	date = ""
	m = _DATE_RE.search(t)
	if m:
		date = ocr_purchase._norm_date(m.group(1))

	return {
		"patient_name":      patient,
		"patient_age":       age,
		"patient_gender":    gender,
		"doctor_name":       doctor,
		"doctor_reg_no":     reg_no,
		"doctor_phone":      phone,
		"prescription_date": date,
	}


# --------------------------------------------------------------------------- #
# Medicine-line parsing (Tesseract branch)                                    #
# --------------------------------------------------------------------------- #


# Lines that are definitely NOT medicine rows — skip them before medicine parse.
_NOISE_LINE_RE = re.compile(
	r"^(?:patient|name|age|sex|gender|date|address|contact|phone|mobile|"
	r"follow\s*up|next\s*visit|advice|note|notes|complaints?|diagnosis|"
	r"history|signature|clinic|hospital|pharmacy|pmdc|reg\.?\s*no|"
	r"temperature|bp|pulse|weight|height|allergy|allergies|"
	r"rx\.?|r\/|dr\.|doctor|physician|thank)\b",
	re.I,
)


# Detect an item-line. Primary marker = a dosage-form keyword OR a strength token
# OR a bullet/number marker.
_ITEM_MARKER_RE = re.compile(
	r"^\s*(?:\d+[.)]\s+|[-•*]\s+|rx\.?\s+)?"
	r"(?:tab|cap|syp|syr|syrup|inj|oint|cream|drops?|susp|inhaler|supp)\.?\s+",
	re.I,
)


def parse_medicine_lines(raw_text):
	"""Walk OCR text lines and extract prescription items with dose/duration/qty."""
	out = []
	for raw_line in (raw_text or "").splitlines():
		line = raw_line.strip(" \t·|")
		if len(line) < 3:
			continue
		if _NOISE_LINE_RE.match(line):
			continue

		# Candidate signals — any of these makes the line a likely medicine row.
		has_form_marker = bool(_ITEM_MARKER_RE.search(line))
		has_strength    = bool(_STRENGTH_RE.search(line))
		has_dose_sig    = bool(_PLUS_PATTERN_RE.search(line)) or parse_frequency(line) > 0
		has_duration    = bool(_DURATION_RE.search(line))
		if not (has_form_marker or has_strength or has_dose_sig or has_duration):
			continue

		form, default_uom = parse_form(line)
		strength = parse_strength(line)
		freq     = parse_frequency(line)
		dur      = parse_duration_days(line)
		dispense = parse_dispense_qty(line)

		# Compose a cleaned medicine name — drop the form keyword, the strength
		# token, the dose pattern, duration phrase and "disp" phrase.
		name = line
		# Strip leading bullet / row-number
		name = re.sub(r"^\s*(?:\d+[.)]\s+|[-•*]\s+|rx\.?\s+)", "", name, flags=re.I)
		# Strip dosage-form prefix
		for rx, _, _ in _FORM_PATTERNS:
			name = rx.sub("", name)
		# Strip strength token
		if strength:
			name = _STRENGTH_RE.sub("", name)
		# Strip +pattern + "every N hours"
		name = _PLUS_PATTERN_RE.sub("", name)
		name = _EVERY_N_HOURS_RE.sub("", name)
		# Strip duration phrase
		name = _DURATION_RE.sub("", name)
		# Strip dispense phrase
		name = _DISPENSE_RE.sub("", name)
		# Strip common "after food" / "with water" tails (preserve as instructions)
		instructions = ""
		for kw in ("after food", "before food", "before meals", "after meals",
		           "with water", "with milk", "empty stomach"):
			if kw in line.lower():
				instructions = kw if not instructions else f"{instructions}; {kw}"
				name = re.sub(kw, "", name, flags=re.I)
		# Strip shorthand freq tokens from the name so they don't pollute matching
		for key in sorted(_FREQ_SHORTHAND.keys(), key=len, reverse=True):
			name = re.sub(rf"\b{re.escape(key)}\b", "", name, flags=re.I)
		# Collapse whitespace + trim trailing punctuation
		name = re.sub(r"\s{2,}", " ", name).strip(" .,:;-()[]{}")
		if len(name) < 2:
			continue

		# Compute qty — prefer explicit dispense, else frequency × duration.
		qty = dispense if dispense > 0 else compute_qty(freq, dur)

		# Build dose_pattern string that round-trips to the UI.
		dose_pattern = ""
		m = _PLUS_PATTERN_RE.search(line)
		if m:
			dose_pattern = m.group(0)
		elif freq > 0:
			dose_pattern = {1: "OD", 2: "BD", 3: "TDS", 4: "QID"}.get(freq, f"{freq}x daily")

		row = {
			"name":              name,
			"strength":          strength,
			"form":              form,
			"dose_pattern":      dose_pattern,
			"frequency_per_day": freq,
			"duration_days":     dur,
			"qty":               qty,
			"uom":               default_uom,
			"instructions":      instructions,
			"raw_line":          raw_line.strip(),
		}
		out.append(row)
	return out


# --------------------------------------------------------------------------- #
# Main extraction entrypoint                                                  #
# --------------------------------------------------------------------------- #


def _extract_tesseract(file_url):
	"""Run the local OCR pipeline → raw text + rule-parsed items + header info."""
	ocr_common.ensure_deps_or_install(blocking=True)
	image_bytes, _mime = ocr_common.coerce_image_bytes(file_url)
	if ocr_common.get_preprocess():
		image_bytes = ocr_common.preprocess(image_bytes)
	words = ocr_common.ocr_words(image_bytes, ocr_common.get_lang())
	if not words:
		return None
	lines     = ocr_common.group_lines(words)
	raw_text  = "\n".join(ln["text"] for ln in lines)
	conf      = ocr_common.avg_confidence(words)
	header    = extract_patient_doctor(raw_text)
	items     = parse_medicine_lines(raw_text)
	return {
		**header,
		"items":          items,
		"raw_text":       raw_text,
		"raw_lines":      [ln["text"] for ln in lines],
		"ocr_confidence": conf,
		"ocr_quality":    "low" if conf and conf < 60 else ("good" if conf >= 80 else "ok"),
		"engine_used":    "Tesseract (local)",
	}


def _auto_should_escalate(payload):
	"""Auto-mode escalation: too few items, low confidence, or no patient/doctor.
	Only returns True if we have a vision-capable AI backend to escalate to."""
	if not ai_rectifier._is_vision_capable():
		return False
	items = payload.get("items") or []
	conf  = payload.get("ocr_confidence") or 0
	if len(items) < 2:
		return True
	if conf and conf < 55:
		return True
	# All patient+doctor fields empty despite 2+ items? OCR probably misread.
	if not (payload.get("patient_name") or payload.get("doctor_name")):
		return True
	return False


@frappe.whitelist()
def extract_prescription(file_url, force_refresh=0):
	"""
	Extract prescription from an uploaded image/PDF.

	Returns a payload with patient + doctor + items + engine_used + raw_text.
	Honours Pharmacy Settings → pos_ocr_engine_mode:
	  * Always Vision    — call ai_rectifier.rx_vision_extract (skip OCR)
	  * Always Tesseract — local rules only (handwritten will fare poorly)
	  * Auto (default)   — Tesseract first; re-scan with Vision if the
	                       output looks weak AND vision is available.
	"""
	if not ocr_common.is_pos_ocr_enabled():
		frappe.throw(_("Prescription OCR is disabled. Enable it in Pharmacy Settings → Prescription OCR (POS)."))

	cache_key = f"rx_ocr::{file_url}"
	if not cint(force_refresh):
		try:
			import json as _json
			raw = frappe.cache().get_value(cache_key)
			if raw:
				payload = _json.loads(raw) if isinstance(raw, (str, bytes)) else raw
				payload["served_from_cache"] = True
				return payload
		except Exception:
			pass

	mode    = ocr_common.get_pos_ocr_engine_mode()
	payload = None
	notes   = []

	if mode == "Always Vision":
		try:
			payload = ai_rectifier.rx_vision_extract(file_url)
		except Exception as e:
			notes.append(f"Vision failed: {str(e)[:140]}")
			# Fall through to Tesseract so the user gets *something*.
			try:
				payload = _extract_tesseract(file_url)
				if payload:
					payload["engine_used"] = "Tesseract (Vision fallback)"
			except Exception as e2:
				frappe.throw(_("Vision and Tesseract both failed. Last error: {0}").format(str(e2)[:200]))

	elif mode == "Always Tesseract":
		payload = _extract_tesseract(file_url)
		if not payload:
			frappe.throw(_("Tesseract produced no readable text. Try a sharper photo."))

	else:  # Auto
		try:
			payload = _extract_tesseract(file_url)
		except Exception as e:
			notes.append(f"Tesseract failed: {str(e)[:140]}")
			payload = None

		if payload is None or _auto_should_escalate(payload):
			if ai_rectifier._is_vision_capable():
				try:
					v = ai_rectifier.rx_vision_extract(file_url)
					# Keep Tesseract raw_text so the user can see what OCR found
					if payload and payload.get("raw_text"):
						v["raw_text"]       = payload["raw_text"]
						v["raw_lines"]      = payload.get("raw_lines", [])
						v["ocr_confidence"] = payload.get("ocr_confidence", 0)
						v["ocr_quality"]    = payload.get("ocr_quality", "")
					payload = v
					notes.append("Auto-escalated to Vision (Tesseract was weak)")
				except Exception as e:
					notes.append(f"Vision escalation failed: {str(e)[:140]}")
					if payload is None:
						frappe.throw(_("Both Tesseract and Vision extraction failed."))
			elif payload is None:
				frappe.throw(_("Tesseract produced no readable text and no Vision AI is configured."))

	if payload is None:
		frappe.throw(_("Extraction returned no payload — unexpected."))

	payload["engine_mode"] = mode
	payload["notes"]       = "; ".join(notes) if notes else ""
	payload["served_from_cache"] = False

	try:
		import json as _json
		frappe.cache().set_value(cache_key, _json.dumps(payload, default=str), expires_in_sec=3600)
	except Exception:
		pass

	return payload


# --------------------------------------------------------------------------- #
# Name-only extraction — POS wizard uses this to pull just medicine names      #
# with aggressive cleanup; patient/doctor/dose/qty are discarded server-side.  #
# --------------------------------------------------------------------------- #


_INSTRUCTION_KEYWORDS = (
	"after food", "before food", "before meals", "after meals",
	"with water", "with milk", "empty stomach",
	"morning", "evening", "afternoon", "night", "bedtime",
	"daily", "once", "twice", "thrice",
)


# Column-header synonyms that indicate the "medicine name" column.
# Normalised form (lowercase, no punctuation). Covers every variation the
# cashier is likely to see across clinics / invoices / prescriptions:
#   Item / Items / Item Name / Item Code / Item Description
#   Description / Particulars / Product / Product Name / Product Description
#   Product / Service        (compound phrase joined by "/")
#   Name of Product          (compound phrase joined by "of")
#   Medicine / Medicines / Medicine Name / Medication / Drug / Drug Name
#   Generic / Brand / Brand Name / Article / Article Name / SKU / Model
_RX_NAME_HEADER_TOKENS = frozenset({
	"item", "items", "itemname", "itemcode", "itemdescription", "itemno", "itm",
	"name", "names", "nameof", "nameofproduct", "nameofservice",
	"nameofproductservice", "nameofitem", "nameofmedicine", "nameofdrug",
	"description", "desc", "descr", "details", "particulars",
	"medicine", "medicines", "medicinename",
	"medication", "medications",
	"drug", "drugs", "drugname",
	"product", "products", "productname", "productdescription",
	"service", "services", "productservice", "productorservice",
	"generic", "genericname", "brand", "brandname",
	"article", "articlename",
	"sku", "model", "modelname",
	"rx", "prescription", "code",
})

# Connective words that can appear BETWEEN two name-classified header words
# without breaking the name column span (e.g. "Name of Product", "Brand & Sku",
# "Drug / Medicine"). Normalised.
_RX_NAME_CONNECTIVES = frozenset({
	"of", "and", "or", "the", "a", "an", "to", "for",
	"", "slash", "dash", "amp",
})

# Other header-looking tokens we use only to detect where the name-column
# ends (so we can bound its x-range). Not stored anywhere.
_RX_OTHER_HEADER_TOKENS = frozenset({
	"dose", "dosage", "sig", "regimen",
	"qty", "quantity", "pcs", "units", "unit", "uom",
	"days", "duration", "period", "freq", "frequency",
	"instruction", "instructions", "advice", "notes",
	"strength", "mg", "ml", "mcg",
	"pack", "packing", "size", "batch", "batchno", "lot", "lotno",
	"exp", "expiry", "expdate", "mfg", "mfgdate",
	"rate", "price", "mrp", "amount", "total", "value",
	"sr", "srno", "sno", "no", "serial", "slno",
	"hsn", "sac", "gst", "tax",
})


# Footer / non-row keywords — line in the table body matching one of these
# is skipped (common after the item list: total/signature/notes, etc.).
_RX_TABLE_STOP_RE = re.compile(
	r"^\s*(?:sub\s*total|grand\s*total|net\s*total|total|payable|balance|"
	r"advice|instructions?|notes?|remarks?|signature|follow\s*up|next\s*visit|"
	r"thank\s*you|advice\s*:)\b",
	re.I,
)


def _rx_header_class(text):
	"""Return 'name', 'other', 'glue', or '' for an OCR'd header token.

	'glue' = a small connective word ("of", "/", "&") that can appear BETWEEN
	two name-classified words without breaking the name column span (e.g.
	``Name of Product``, ``Brand & Sku``).
	"""
	toks = ocr_purchase._alt_header_tokens(text or "")
	for cand in toks:
		if cand in _RX_NAME_HEADER_TOKENS:
			return "name"
	for cand in toks:
		if cand in _RX_OTHER_HEADER_TOKENS:
			return "other"
	# Treat short connectives / punctuation-only words as glue.
	stripped = re.sub(r"[^A-Za-z0-9]+", "", (text or "")).lower()
	if stripped in _RX_NAME_CONNECTIVES or not stripped:
		return "glue"
	return ""


# Physical gap (in pixels) above which two adjacent name-classified words
# are treated as belonging to different columns — e.g. "Item Code … Medicine
# Name" instead of being merged into one span.
_RX_NAME_SPAN_GAP = 80


def _alpha_ratio(s):
	letters = sum(1 for ch in (s or "") if ch.isalpha())
	alnum   = sum(1 for ch in (s or "") if ch.isalnum())
	return (letters / alnum) if alnum else 0.0


def _find_name_column(lines):
	"""Scan the first ~40 OCR lines for a medicine-name column header
	(``Item`` / ``Medicine`` / ``Description`` / ``Item Name`` / ``Item Code``…).

	Consecutive name-classified words on the same line merge into one span,
	UNLESS they're separated by a large physical gap (that would mean two
	separate columns such as "Item Code … Medicine Name"). When multiple
	plausible name-column spans exist, prefer the one whose data in the
	rows below is most alphabetic — numeric codes lose to real names.

	Returns (header_idx, x_start, x_end) — the x-range to pull row values
	from — or (None, None, None) if no name column is detected.
	"""
	for idx in range(min(len(lines or []), 40)):
		words = (lines[idx] or {}).get("words") or []
		if not words:
			continue
		classed = [(w, _rx_header_class(w.get("text") or "")) for w in words]
		if not any(c == "name" for (_w, c) in classed):
			continue
		# Reject single-word section labels like "ITEMS" that aren't a real
		# column header. Require ≥ 2 real (non-glue) classified words OR a
		# multi-word compound name span (e.g. "Item Name", "Item Code").
		classified_count = sum(1 for (_w, c) in classed if c and c != "glue")
		name_word_count  = sum(1 for (_w, c) in classed if c == "name")
		if classified_count < 2 and name_word_count < 2:
			continue

		# Build candidate name-spans. A span is a run of name-classified
		# words PLUS any glue words (of / & / / / and) that sit between two
		# name-classified words. Small physical gaps are tolerated; large
		# ones end the span. "Other"-classified words always end the span.
		spans = []  # each item: (start_idx, end_idx, left_px, right_px)
		i = 0
		n = len(classed)
		while i < n:
			if classed[i][1] != "name":
				i += 1
				continue
			j = i
			while j + 1 < n:
				nxt_cls = classed[j + 1][1]
				if nxt_cls == "other":
					break
				prev = classed[j][0]
				nxt  = classed[j + 1][0]
				gap  = nxt["left"] - (prev["left"] + prev["width"])
				if gap > _RX_NAME_SPAN_GAP:
					break
				if nxt_cls == "name":
					j += 1
					continue
				if nxt_cls == "glue":
					# Glue only extends the span if a name-class word
					# follows it — otherwise it's trailing noise.
					has_name_after = any(
						classed[k][1] == "name"
						for k in range(j + 2, min(n, j + 4))
					)
					if not has_name_after:
						break
					j += 1
					continue
				# Unknown class → end span
				break
			spans.append((i, j,
				classed[i][0]["left"],
				classed[j][0]["left"] + classed[j][0]["width"]))
			i = j + 1
		if not spans:
			continue

		def _bounds(span):
			si, sj, left, right = span
			# Left boundary: midpoint between the nearest REAL (non-glue)
			# header word left of the span and this span's left edge.
			prev_right = 0
			for k in range(si - 1, -1, -1):
				w, c = classed[k]
				if c and c != "glue":
					prev_right = w["left"] + w["width"]
					break
			# Right boundary: same, but to the right.
			next_left = 10 ** 6
			for k in range(sj + 1, n):
				w, c = classed[k]
				if c and c != "glue":
					next_left = w["left"]
					break
			x_start = ((prev_right + left) // 2) if prev_right else 0
			x_end   = ((right + next_left) // 2) if next_left < 10 ** 6 else 10 ** 6
			return x_start, x_end

		if len(spans) == 1:
			xs, xe = _bounds(spans[0])
			return idx, xs, xe

		# Multiple candidate spans — pick the one whose first non-empty data
		# cell is most alphabetic (real names beat numeric codes).
		best = None
		best_score = -1.0
		for span in spans:
			xs, xe = _bounds(span)
			sample = ""
			for ln in lines[idx + 1: idx + 8]:
				cell_words = [w for w in (ln.get("words") or [])
				              if xs <= (w["left"] + w["width"] // 2) < xe]
				if cell_words:
					sample = " ".join(w["text"] for w in cell_words)
					break
			score = _alpha_ratio(sample)
			if score > best_score:
				best_score = score
				best = (xs, xe)
		xs, xe = best or (0, 10 ** 6)
		return idx, xs, xe
	return None, None, None


def _extract_names_from_table(lines, header_idx, x_start, x_end):
	"""For each line below the header row, take the words whose x-center falls
	in the name column's x-range, clean the result, and return an ordered
	deduped list of medicine names."""
	out = []
	seen = set()
	for ln in lines[header_idx + 1:]:
		words = (ln or {}).get("words") or []
		cell_words = [w for w in words if x_start <= (w["left"] + w["width"] // 2) < x_end]
		if not cell_words:
			continue
		raw = " ".join(w["text"] for w in cell_words).strip()
		if len(raw) < 2:
			continue
		if _RX_TABLE_STOP_RE.match(raw):
			break  # the item table is over
		cleaned = _clean_medicine_name(raw, strip_form=False)
		if not cleaned or len(cleaned) < 2:
			continue
		# Require at least one alpha token ≥ 3 chars so numeric-only cells
		# ("1.", "100") don't sneak in.
		alpha_tokens = [t for t in cleaned.split() if t.isalpha()]
		if not any(len(t) >= 3 for t in alpha_tokens):
			continue
		key = cleaned.lower()
		if key in seen:
			continue
		seen.add(key)
		out.append(cleaned)
	return out


def _clean_and_accept_name(raw, seen, out, strip_form=True):
	"""Clean a raw name cell and append it to `out` (deduped on lowercase).
	Returns True if a name was accepted, False if it was rejected / duplicate.
	Pass ``strip_form=False`` from table-mode callers so a column value like
	"Cough Syrup" survives intact."""
	if not raw:
		return False
	if _RX_TABLE_STOP_RE.match(raw):
		return False
	cleaned = _clean_medicine_name(raw, strip_form=strip_form)
	if not cleaned or len(cleaned) < 2:
		return False
	tokens = [t for t in cleaned.split() if t.isalpha()]
	if not any(len(t) >= 3 for t in tokens):
		return False
	key = cleaned.lower()
	if key in seen:
		return False
	seen.add(key)
	out.append(cleaned)
	return True


def _is_data_number(text):
	"""Return True when `text` looks like a data-column numeric value — a
	leading row-index like ``2.`` or a clean amount like ``10.0``. Used by
	the name-cell walker as a stop signal. OCR noise like ``100m!`` where
	digits outnumber letters also qualifies: those are strength / qty cells
	the name column overran, not part of the medicine name."""
	if not text:
		return False
	digits  = sum(1 for ch in text if ch.isdigit())
	letters = sum(1 for ch in text if ch.isalpha())
	return digits > 0 and digits > letters


def _extract_names_via_cols(lines, header_end_idx, cols):
	"""Pull the name-column value from each data row by walking words
	left-to-right until the first data-column numeric token appears.

	This handles two common OCR failure modes that strict closest-column
	assignment doesn't:
	  * Medicine names that drift past the strict column midpoint
	    (e.g. ``Cough Syrup`` where "Syrup" sits closer to the HSN column
	    center than to the Item column center).
	  * Multi-line wrapped names (e.g. ``Cefspan`` on one line, ``DS Syp``
	    on the next) — handled by ocr_purchase._merge_wrapped_name_lines
	    before the walker runs.

	Words left of the name column (serial numbers, bullets) are skipped.
	"""
	name_col = next((c for c in cols if c[2] == "name"), None)
	if not name_col:
		return []
	name_x_start, _name_x_end, _f, _name_center = name_col
	# Where does the first "real" (non-marker) data column begin? That's
	# the right boundary for the name cell — words past it belong to data.
	real_data_cols = [c for c in cols
	                  if c[2] not in ("name",) and not c[2].startswith("_")]
	real_data_cols.sort(key=lambda c: c[0])
	data_left = real_data_cols[0][0] if real_data_cols else 10 ** 6

	body = ocr_purchase._merge_wrapped_name_lines(lines, header_end_idx, cols)
	out, seen = [], set()
	for ln in body:
		words = ln.get("words") or []
		if not words:
			continue
		# _merge_wrapped_name_lines appends continuation-line words to the
		# end of the anchor row rather than reading-order. Sort by
		# (visual-line, x) so the walker sees the row top→bottom then
		# left→right. Grouping tops into bins of ~25 px keeps slightly
		# drifting Tesseract tops on the same line together — raw (top, x)
		# would scatter them and feed the walker in the wrong order.
		words = sorted(words, key=lambda w: (w["top"] // 25, w["left"] + w["width"] // 2))
		cell_tokens = []
		paren_depth = 0
		for w in words:
			text = w["text"]
			cx = w["left"] + w["width"] // 2
			# Skip serial numbers, bullets, pipe chars left of the name column.
			if cx < name_x_start:
				continue
			# Past the first real data column → name is done.
			if cx >= data_left:
				break
			opens, closes = text.count("("), text.count(")")
			if paren_depth > 0:
				# Inside bracketed phrase like "(pack of 10)" — keep every
				# token, numeric or not, until the brackets close.
				cell_tokens.append(text)
				paren_depth = max(0, paren_depth + opens - closes)
				continue
			# Outside parens: first data-numeric token ends the name cell.
			if _is_data_number(text):
				break
			cell_tokens.append(text)
			paren_depth = max(0, paren_depth + opens - closes)
		if not cell_tokens:
			continue
		raw = " ".join(cell_tokens).strip()
		if _RX_TABLE_STOP_RE.match(raw):
			break
		_clean_and_accept_name(raw, seen, out, strip_form=False)
	return out


def _try_table_extraction(file_url):
	"""Attempt table-aware name extraction via Tesseract word positions.

	Priority:
	  1. The strict ``ocr_purchase._find_header_row`` — multi-line header
	     detection + closest-column + wrapped-name merging. Needed for
	     invoice / purchase-order layouts where the table header is a full
	     "Sr. | Item | Qty | Rate | Amount …" row and section labels like
	     "ITEMS" alone would otherwise create false positives.
	  2. Fallback light prescription detector ``_find_name_column`` — for
	     hand-written / minimal prescriptions that only have a Medicine
	     column and no numeric columns the strict detector requires.

	Returns (names, status) where status is a short diagnostic:
	    ('ok',          "strict|light")  — table found and names extracted
	    ('no-header',   "")               — OCR ran but no table header detected
	    ('no-words',    "")               — OCR returned no words
	    ('error',       "<msg>")          — exception while running OCR
	"""
	try:
		ocr_common.ensure_deps_or_install(blocking=True)
		image_bytes, _mime = ocr_common.coerce_image_bytes(file_url)
		if ocr_common.get_preprocess():
			image_bytes = ocr_common.preprocess(image_bytes)
		words = ocr_common.ocr_words(image_bytes, ocr_common.get_lang())
		if not words:
			return None, ("no-words", "")
		lines = ocr_common.group_lines(words)

		# Strict detector first.
		strict_err = ""
		try:
			kw_map = ocr_purchase._all_header_keywords()
			hdr_start, hdr_end, cols = ocr_purchase._find_header_row(lines, kw_map)
			if hdr_start is not None and cols and any(c[2] == "name" for c in cols):
				names = _extract_names_via_cols(lines, hdr_end, cols)
				if names:
					return names, ("ok", "strict")
		except Exception as e:
			strict_err = str(e)[:200]

		# Light fallback — pure prescription layout with no numeric columns.
		hdr_idx, x_start, x_end = _find_name_column(lines)
		if hdr_idx is not None:
			names = _extract_names_from_table(lines, hdr_idx, x_start, x_end)
			if names:
				return names, ("ok", "light")
		msg = f"strict error: {strict_err}" if strict_err else "no-header"
		return None, ("no-header", msg)
	except Exception as e:
		return None, ("error", f"{type(e).__name__}: {str(e)[:200]}")


def _clean_medicine_name(name, strip_form=True):
	"""Aggressively reduce an OCR'd line to just the medicine's brand/base name.
	Idempotent — safe to call on an already-cleaned name.

	``strip_form`` (default True) controls removal of form tokens like
	Tab/Cap/Syp/Inj. In text-mode (strict parse) we always want to strip
	them because they're prefixes like "Tab Panadol" where the form word
	is redundant. In table-mode the column IS the medicine name, so form
	words that appear are usually meaningful (e.g. "Cough Syrup", "Ear Drops")
	and should be kept.
	"""
	if not name:
		return ""
	n = name
	# Leading bullet / row-number / rx marker
	n = re.sub(r"^\s*(?:\d+[.)]\s+|[-•*]\s+|rx\.?\s+)", "", n, flags=re.I)
	# Dosage-form tokens anywhere (Tab/Cap/Syp/Inj/…)
	if strip_form:
		for rx, _label, _uom in _FORM_PATTERNS:
			n = rx.sub(" ", n)
	# Strength (500mg, 10ml, 5%, …)
	n = _STRENGTH_RE.sub(" ", n)
	# Dose patterns + frequency phrases
	n = _PLUS_PATTERN_RE.sub(" ", n)
	n = _EVERY_N_HOURS_RE.sub(" ", n)
	n = _DURATION_RE.sub(" ", n)
	n = _DISPENSE_RE.sub(" ", n)
	for key in sorted(_FREQ_SHORTHAND.keys(), key=len, reverse=True):
		n = re.sub(rf"\b{re.escape(key)}\b", " ", n, flags=re.I)
	# Instruction phrases
	for kw in _INSTRUCTION_KEYWORDS:
		n = re.sub(rf"\b{re.escape(kw)}\b", " ", n, flags=re.I)
	# Drop bracketed notes "(for cough)"
	n = re.sub(r"\([^)]*\)", " ", n)
	n = re.sub(r"\[[^\]]*\]", " ", n)
	# Keep letters / digits / hyphen / space
	n = re.sub(r"[^A-Za-z0-9\-\s]", " ", n)
	# Trim stray numeric tails / leading indices
	n = re.sub(r"^\s*\d+\s+", "", n)
	n = re.sub(r"\s+\d+\s*$", "", n)
	# Collapse whitespace
	n = re.sub(r"\s{2,}", " ", n).strip(" -")
	if len(n) < 2:
		return ""
	# "Mangled table row" trim: when OCR has merged a whole table row into one
	# text line (``Paracetamol 3004 B1234 12 26 2 20 00 ...``), keep only the
	# clean prefix before the first standalone digit-only token. Triggers only
	# when there are ≥2 numeric tokens after the first word, so clean names
	# like "Panadol 500mg" (which has one strength token already stripped) or
	# "Brufen 400" aren't over-trimmed.
	_parts = n.split()
	if len(_parts) >= 3:
		_num = re.compile(r"^\d[\d.,]*$")
		numeric_after_first = sum(1 for p in _parts[1:] if _num.match(p))
		if numeric_after_first >= 2:
			for _i, _p in enumerate(_parts):
				if _i == 0:
					continue
				if _num.match(_p):
					n = " ".join(_parts[:_i])
					break
	# Title-case only if the string is all-lower or all-upper so mixed-case
	# brands like "AugmentinDS" survive cleanup.
	if n == n.lower() or n == n.upper():
		n = n.title()
	return n


# Match-status thresholds. Keep in sync with the frontend badge logic.
_EXACT_THRESHOLD = 0.92
_FUZZY_THRESHOLD = 0.55


def _classify_match(name, candidates):
	"""Pick a (status, top_candidate) tuple for a cleaned name against ranked
	catalog candidates. status ∈ {'exact', 'fuzzy', 'none'}."""
	if not candidates:
		return "none", None
	top = candidates[0]
	conf = float(top.get("confidence") or 0)
	nm_lower = (name or "").lower().strip()
	if (
		conf >= _EXACT_THRESHOLD
		or nm_lower == (top.get("item_name") or "").lower().strip()
		or nm_lower == (top.get("item_code") or "").lower().strip()
	):
		return "exact", top
	if conf >= _FUZZY_THRESHOLD:
		return "fuzzy", top
	return "none", top


def _harvest_candidate_names(items, raw_text):
	"""Produce an ordered, deduplicated list of candidate medicine names tagged
	by their origin: ``parse`` for lines the strict regex parser matched
	(strong form/strength/dose signal) and ``harvest`` for extras swept from
	the raw text (weaker — the matcher decides whether they stay).

	Returns a list of {name, origin} dicts in document order.
	"""
	seen = set()
	ordered = []

	def _push(nm, origin):
		cleaned = _clean_medicine_name(nm or "")
		if not cleaned or len(cleaned) < 3:
			return
		key = cleaned.lower()
		if key in seen:
			return
		seen.add(key)
		ordered.append({"name": cleaned, "origin": origin})

	for it in items or []:
		_push(it.get("name"), "parse")

	for raw in (raw_text or "").splitlines():
		line = raw.strip(" \t·|")
		if len(line) < 3:
			continue
		if _NOISE_LINE_RE.match(line):
			continue
		cleaned = _clean_medicine_name(line)
		if not cleaned:
			continue
		# Require at least one alpha token of length ≥ 3 so we don't harvest
		# noise like "1 2" or "x 5".
		tokens = [t for t in cleaned.split() if t.isalpha()]
		if not any(len(t) >= 3 for t in tokens):
			continue
		_push(cleaned, "harvest")

	return ordered


@frappe.whitelist()
def extract_medicine_names(file_url, force_refresh=0):
	"""POS-only entrypoint: extract medicine names from a prescription image /
	PDF and match them against the catalog in one call.

	Extraction priority:
	  1. **Table-aware** — if the image has a column header like Item /
	     Medicine / Description / Item Code / Item Name, pull only the
	     values under that column (most reliable; ignores every other field
	     automatically).
	  2. **Text fallback** — strict regex parser on OCR lines (form/strength/
	     dose signals) PLUS a loose sweep over every non-noise line.
	     Loose-sweep extras that fail to catalog-match are DROPPED so the
	     list stays free of garbage lines like dates, doctor info, totals.

	Each returned row carries:
	    name        — cleaned medicine name (brand / base)
	    status      — 'exact' | 'fuzzy' | 'none'
	    item_code   — linked catalog code when status=='exact', else ''
	    item_name   — linked catalog label when status=='exact', else ''
	    uom         — catalog UOM when status=='exact', else ''
	    confidence  — top candidate score (0-1)
	    candidates  — up to 5 ranked candidates [{item_code,item_name,uom,confidence}]
	"""
	full = extract_prescription(file_url, force_refresh=force_refresh)
	items = full.get("items") or []
	raw_text = full.get("raw_text") or ""

	# 1. Prefer table-aware extraction when a Medicine/Item/Description
	#    column header is detectable. Tagged 'table' so no filtering.
	source = "text"
	cand = []
	table_names, (table_state, table_detail) = _try_table_extraction(file_url)
	if table_names:
		source = "table-" + table_detail  # table-strict | table-light
		cand = [{"name": nm, "origin": "table"} for nm in table_names]
	else:
		cand = _harvest_candidate_names(items, raw_text)

	# 2. Match each candidate against the catalog in a single batch call.
	match_res = ocr_purchase.match_catalog_items([{"name": c["name"]} for c in cand])
	matches_by_idx = match_res.get("matches") or []

	rows = []
	dropped = 0
	for i, c in enumerate(cand):
		name = c["name"]
		origin = c.get("origin", "text")
		m = matches_by_idx[i] if i < len(matches_by_idx) else {}
		candidates = list(m.get("candidates") or [])[:5]
		status, top = _classify_match(name, candidates)

		# Filter noise: in text-mode (no table header detected) both the
		# strict regex parser and the loose sweep pick up stray lines like
		# dates, patient info, totals, boilerplate. A row that doesn't
		# catalog-match in either mode is almost always OCR noise, and the
		# user explicitly asked for rows-with-no-catalog-match to be
		# suppressed. Only ``table`` origin bypasses this — table detection
		# is a strong signal that the row really is a medicine.
		if origin != "table" and status == "none":
			dropped += 1
			continue

		rows.append({
			"name":        name,
			"status":      status,
			"item_code":   (top.get("item_code") or "") if (top and status == "exact") else "",
			"item_name":   (top.get("item_name") or "") if (top and status == "exact") else "",
			"uom":         (top.get("uom") or "")       if (top and status == "exact") else "",
			"confidence":  round(float(top.get("confidence") or 0), 3) if top else 0.0,
			"candidates":  candidates,
		})

	return {
		"names":             rows,
		"source":            source,              # 'table-strict' | 'table-light' | 'text'
		"dropped_noise":     dropped,             # count of filtered rows
		"table_state":       table_state,         # ok | no-header | no-words | error
		"table_detail":      table_detail,        # human-readable reason when table detection didn't fire
		"engine_used":       full.get("engine_used", ""),
		"engine_mode":       full.get("engine_mode", ""),
		"notes":             full.get("notes", ""),
		"raw_text":          raw_text,
		"ocr_confidence":    full.get("ocr_confidence", 0),
		"ocr_quality":       full.get("ocr_quality", ""),
		"served_from_cache": full.get("served_from_cache", False),
	}


@frappe.whitelist()
def rematch_name(name):
	"""Re-run catalog matching for a single user-edited name. Returns the same
	per-row shape extract_medicine_names produces, so the UI can swap the row
	in place as the cashier types."""
	cleaned = _clean_medicine_name(name or "") or (name or "").strip()
	if not cleaned:
		return {
			"name":       (name or "").strip(),
			"status":     "none",
			"item_code":  "", "item_name": "", "uom": "",
			"confidence": 0.0, "candidates": [],
		}
	match_res = ocr_purchase.match_catalog_items([{"name": cleaned}])
	m = (match_res.get("matches") or [{}])[0]
	candidates = list(m.get("candidates") or [])[:5]
	status, top = _classify_match(cleaned, candidates)
	return {
		"name":        cleaned,
		"status":      status,
		"item_code":   (top.get("item_code") or "") if (top and status == "exact") else "",
		"item_name":   (top.get("item_name") or "") if (top and status == "exact") else "",
		"uom":         (top.get("uom") or "")       if (top and status == "exact") else "",
		"confidence":  round(float(top.get("confidence") or 0), 3) if top else 0.0,
		"candidates":  candidates,
	}


# --------------------------------------------------------------------------- #
# Catalog matching — reuses ocr_purchase.match_catalog_items then boosts       #
# candidates whose item_name contains the exact strength token.                #
# --------------------------------------------------------------------------- #


def _strength_in(text, strength):
	"""Case-insensitive, ignore spaces. '500 mg' matches 'Panadol 500mg'."""
	if not strength:
		return False
	ns_text = re.sub(r"\s+", "", (text or "").lower())
	ns_tok  = re.sub(r"\s+", "", strength.lower())
	return ns_tok in ns_text


@frappe.whitelist()
def match_prescription_items(items):
	"""
	Run ocr_purchase.match_catalog_items with the medicine `name` field, then
	post-sort each candidate list so items whose `item_name` contains the
	exact extracted strength (e.g. "500mg") rank above identically-named
	variants with a different strength. Adds a `strength_boost` flag so the
	UI can show a small badge.
	"""
	items = frappe.parse_json(items) if isinstance(items, str) else (items or [])

	# Feed just the name to the catalog matcher. Preserve strength for post-sort.
	base_items = [{"name": (it.get("name") or "")} for it in items]
	base = ocr_purchase.match_catalog_items(base_items)

	out = []
	for i, m in enumerate(base.get("matches", []) or []):
		strength = (items[i].get("strength") or "") if i < len(items) else ""
		candidates = list(m.get("candidates") or [])

		if strength and candidates:
			for c in candidates:
				c["strength_boost"] = 1 if _strength_in(c.get("item_name", ""), strength) else 0
			# Stable sort: strength_boost desc, then original confidence desc.
			candidates.sort(key=lambda c: (c.get("strength_boost", 0), c.get("confidence", 0)), reverse=True)
		else:
			for c in candidates:
				c["strength_boost"] = 0

		out.append({
			"index":      i,
			"extracted":  items[i] if i < len(items) else m.get("extracted", {}),
			"candidates": candidates,
		})

	return {"matches": out}


# --------------------------------------------------------------------------- #
# Cart helper — resolve item details for a chosen item_code, honouring the    #
# Pharmacy Settings selling-price source. Called from the wizard after the    #
# user picks a catalog match, so the row that lands in _cart is identical to  #
# what a normal POS search → add would produce.                               #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def resolve_cart_item(item_code):
	"""Return item details + pricing ready to push into the POS cart.

	Reuses the medicine.search_medicine path with a code-exact filter so the
	resulting rate / UOM / batch list is bit-for-bit identical to what the
	POS search panel would hand the cashier.
	"""
	from pharmacy_pos.pharmacy_pos.api import medicine
	if not item_code:
		frappe.throw(_("item_code required"))
	if not frappe.db.exists("Item", item_code):
		frappe.throw(_("Unknown item: {0}").format(item_code))

	# search_medicine fuzzily matches names; we pass the item_code as the query
	# AND filter by exact code afterwards. This keeps the single-source-of-truth
	# pricing logic in medicine.py rather than duplicating it here.
	res = medicine.search_medicine(query=item_code, page=1, page_size=5)
	for it in (res.get("items") or []):
		if it.get("item_code") == item_code:
			rate = flt(it.get("price_list_rate") or it.get("standard_rate") or 0)
			it["rate"]      = rate
			it["base_rate"] = rate
			it["selected_uom"] = it.get("stock_uom") or ""
			return it

	# Fallback — item exists but isn't flagged is_medicine (edge case).
	doc = frappe.get_cached_doc("Item", item_code)
	return {
		"item_code":            item_code,
		"item_name":            doc.item_name,
		"stock_uom":            doc.stock_uom,
		"selected_uom":         doc.stock_uom,
		"rate":                 flt(doc.standard_rate or 0),
		"base_rate":            flt(doc.standard_rate or 0),
		"has_batch_no":         bool(getattr(doc, "has_batch_no", 0)),
		"requires_prescription":bool(getattr(doc, "requires_prescription", 0)),
		"actual_qty":           0,
		"uom_conversions":      [],
		"batches":              [],
	}
