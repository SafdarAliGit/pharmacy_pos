"""
AI Rectifier — post-processes rule-based OCR output into clean line items.

Called from ocr_purchase.extract_from_file when:
  (a) ai_backend is configured in Pharmacy Settings, AND
  (b) ai_trigger condition is met (default: rule parse returned <2 rows).

Also exposed directly via rectify_now() for the Review step's "Retry with AI" button.

Strategy:
  1. Vision-first (when file_url is given AND backend supports image input) —
     send the image/PDF page to the model and ask it to return header fields
     AND items in one JSON.
  2. Rectify — give the model the raw OCR text AND the rule-based attempt.
     Ask it to fix merged cells, reassign tokens, fill missing batch/expiry.
  3. Extract-fallback — if rectify returns no valid items, we fall back to
     pure extraction (model sees only raw text, builds items from scratch).

All backends return a JSON object: {"items": [{name, pack, batch_no, expiry, mfg_date, qty, uom, rate, discount_pct, amount}, ...]}

Credentials are read from the encrypted Password fields on Pharmacy Settings.
"""

import base64
import json
import re
import urllib.request
import urllib.error

import frappe
from frappe import _


CANONICAL_FIELDS = (
	"name", "pack", "batch_no", "expiry", "mfg_date",
	"qty", "uom", "rate", "discount_pct", "amount",
)

AI_DEFAULT_MODELS = {
	"Ollama (Local, Free)": "qwen2.5:3b-instruct",
	"OpenAI":               "gpt-4o-mini",
	"Anthropic":            "claude-3-5-haiku-latest",
	"Google Gemini":        "gemini-2.0-flash",
}


# Curated model catalog surfaced to the Settings page dropdown. The tiers help
# users on starter VPSs find a usable local model without trial-and-error.
#   tier:    "fast" | "balanced" | "quality" | "vision"
#   vision:  True when the model can read images directly (skips OCR)
#   ram_gb:  rough peak memory while generating (Q4 quants for Ollama)
#   latency: human-readable expected per-invoice latency on typical hardware
#   note:    one-line description for the dropdown row
AI_MODEL_CATALOG = {
	"Ollama (Local, Free)": [
		# --- text-only, smallest first ---
		{"id": "qwen2.5:0.5b-instruct",   "label": "Qwen2.5 0.5B (ultra-fast, weak)", "tier": "fast",     "vision": False, "ram_gb": 1,  "latency": "2-5s",  "note": "Only useful when rule parse is already good — AI mostly echoes."},
		{"id": "qwen2.5:1.5b-instruct",   "label": "Qwen2.5 1.5B (fast)",              "tier": "fast",     "vision": False, "ram_gb": 2,  "latency": "3-8s",  "note": "Good starter model. Handles simple invoices."},
		{"id": "qwen3:1.7b",              "label": "Qwen3 1.7B (reasoning, slower)",   "tier": "fast",     "vision": False, "ram_gb": 2,  "latency": "15-45s","note": "Reasoning model — thinks before answering. Can be hit-or-miss on invoices."},
		{"id": "qwen2.5:3b-instruct",     "label": "Qwen2.5 3B (recommended)",         "tier": "balanced", "vision": False, "ram_gb": 3,  "latency": "5-15s", "note": "Best quality-per-RAM for pharmacy invoices on a starter VPS."},
		{"id": "llama3.2:3b-instruct",    "label": "Llama 3.2 3B",                     "tier": "balanced", "vision": False, "ram_gb": 3,  "latency": "6-15s", "note": "Alternative to Qwen 3B — try both and pick whichever extracts more rows."},
		{"id": "qwen2.5:7b-instruct",     "label": "Qwen2.5 7B (quality)",             "tier": "quality",  "vision": False, "ram_gb": 6,  "latency": "15-40s","note": "Noticeably better on merged cells / column drift. Needs ~6GB free RAM."},
		{"id": "llama3.1:8b",             "label": "Llama 3.1 8B (quality)",           "tier": "quality",  "vision": False, "ram_gb": 7,  "latency": "20-50s","note": "Strong structured-extraction model. Close to GPT-4o-mini quality."},
		# --- vision-capable (read the image directly, skip OCR) ---
		{"id": "moondream",               "label": "Moondream 2 (tiny vision)",        "tier": "vision",   "vision": True,  "ram_gb": 2,  "latency": "8-20s", "note": "Lightweight vision model. OK for clear printed invoices, weak on handwritten."},
		{"id": "qwen2.5vl:3b",            "label": "Qwen2.5-VL 3B (vision)",           "tier": "vision",   "vision": True,  "ram_gb": 4,  "latency": "15-40s","note": "Good balance for vision on a starter VPS."},
		{"id": "qwen2.5vl:7b",            "label": "Qwen2.5-VL 7B (vision, quality)",  "tier": "vision",   "vision": True,  "ram_gb": 7,  "latency": "30-90s","note": "Excellent at pharmacy invoices directly from image. Needs ~7GB free RAM."},
		{"id": "llava:7b",                "label": "LLaVA 7B (vision)",                "tier": "vision",   "vision": True,  "ram_gb": 6,  "latency": "25-70s","note": "Established vision model. Qwen2.5-VL usually beats it for structured extraction."},
		{"id": "llava:13b",               "label": "LLaVA 13B (vision, big)",          "tier": "vision",   "vision": True,  "ram_gb": 11, "latency": "60-180s","note": "Only if you have ≥12GB free RAM."},
		{"id": "minicpm-v",               "label": "MiniCPM-V (vision)",               "tier": "vision",   "vision": True,  "ram_gb": 6,  "latency": "20-60s","note": "Compact vision model with strong OCR understanding."},
	],
	"OpenAI": [
		{"id": "gpt-4o-mini",             "label": "GPT-4o mini (recommended)",        "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-6s",  "note": "Cheap, fast, vision-capable. ~$0.00015/invoice. Best default for hosted."},
		{"id": "gpt-4o",                  "label": "GPT-4o (quality)",                 "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "3-10s", "note": "Flagship OpenAI — near-perfect pharmacy extraction. ~$0.003/invoice."},
		{"id": "gpt-4.1-mini",            "label": "GPT-4.1 mini",                     "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-6s",  "note": "Newer small-model line — good value if available on your plan."},
		{"id": "gpt-4.1",                 "label": "GPT-4.1 (quality)",                "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "3-10s", "note": "Top OpenAI tier — overkill for most invoices."},
		{"id": "gpt-3.5-turbo",           "label": "GPT-3.5 Turbo (text-only)",        "tier": "balanced", "vision": False, "ram_gb": 0, "latency": "1-3s",  "note": "Legacy text-only; no vision. Prefer 4o-mini."},
	],
	"Anthropic": [
		{"id": "claude-3-5-haiku-latest",   "label": "Claude 3.5 Haiku (recommended)", "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-5s",  "note": "Fast, cheap, vision-capable. Great default."},
		{"id": "claude-3-5-sonnet-latest",  "label": "Claude 3.5 Sonnet (quality)",    "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "3-8s",  "note": "Flagship Anthropic — excellent on messy pharmacy scans."},
		{"id": "claude-3-7-sonnet-latest",  "label": "Claude 3.7 Sonnet",              "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "3-8s",  "note": "Newest Sonnet with reasoning — top-tier extraction."},
		{"id": "claude-haiku-4-5",          "label": "Claude Haiku 4.5",               "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-5s",  "note": "Latest Haiku generation — faster than 3.5 Haiku at similar quality."},
		{"id": "claude-opus-4-5",           "label": "Claude Opus 4.5",                "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "5-15s", "note": "Most capable Anthropic model — expensive, rarely needed for invoices."},
	],
	"Google Gemini": [
		{"id": "gemini-2.0-flash",         "label": "Gemini 2.0 Flash (recommended)",  "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-5s",  "note": "Cheapest vision-capable option — ~$0.0001/invoice. Excellent default."},
		{"id": "gemini-2.0-flash-lite",    "label": "Gemini 2.0 Flash Lite (cheapest)","tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "1-3s",  "note": "Ultra-cheap tier — try first, upgrade if accuracy drops."},
		{"id": "gemini-1.5-flash",         "label": "Gemini 1.5 Flash",                "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-5s",  "note": "Older Flash — Gemini 2.0 usually better. Keep as fallback."},
		{"id": "gemini-1.5-pro",           "label": "Gemini 1.5 Pro (quality)",        "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "4-10s", "note": "Higher-quality Gemini — use when Flash misses rows."},
		{"id": "gemini-2.5-flash",         "label": "Gemini 2.5 Flash",                "tier": "vision",   "vision": True,  "ram_gb": 0, "latency": "2-5s",  "note": "Newer generation — try if available on your API plan."},
	],
}


@frappe.whitelist()
def list_models(backend=""):
	"""
	Return the curated model catalog for the given backend (or all backends
	if empty). Also includes a flag marking the current default. Used by the
	Pharmacy Settings page to populate the AI model dropdown with helpful
	tier/vision/RAM/latency hints instead of a free-text input.
	"""
	backend = (backend or "").strip()
	backends = [backend] if backend else list(AI_MODEL_CATALOG.keys())
	out = {}
	for b in backends:
		models = AI_MODEL_CATALOG.get(b, [])
		default_id = AI_DEFAULT_MODELS.get(b, "")
		out[b] = [
			{**m, "is_default": m["id"] == default_id}
			for m in models
		]
	return {"backends": out, "defaults": AI_DEFAULT_MODELS}


def _vision_capable_from_catalog(backend, model_id):
	"""Prefer the catalog's vision flag over heuristic name matching."""
	for m in AI_MODEL_CATALOG.get(backend, []):
		if m["id"] == model_id:
			return bool(m.get("vision"))
	return None


# --------------------------------------------------------------------------- #
# Settings accessors                                                          #
# --------------------------------------------------------------------------- #


def _settings():
	try:
		return frappe.get_single("Pharmacy Settings")
	except Exception:
		return None


def _cfg(attr, default=""):
	s = _settings()
	return (s and (getattr(s, attr, "") or "")) or default


def _get_backend():
	return _cfg("ai_backend", "").strip()


def _get_model():
	backend = _get_backend()
	return (_cfg("ai_model", "") or AI_DEFAULT_MODELS.get(backend, "")).strip()


def _get_endpoint():
	return _cfg("ai_endpoint", "http://localhost:11434").rstrip("/")


def _get_api_key():
	try:
		from frappe.utils.password import get_decrypted_password
		return get_decrypted_password(
			"Pharmacy Settings", "Pharmacy Settings", "ai_api_key", raise_exception=False
		) or ""
	except Exception:
		return ""


def is_enabled():
	return bool(_get_backend())


@frappe.whitelist()
def ai_status():
	"""
	Lightweight introspection for the OCR Review step — tells the UI whether
	to show/enable the vision-rescan button, and which model is in use.
	"""
	backend = _get_backend()
	model   = _get_model()
	return {
		"enabled":        bool(backend),
		"backend":        backend,
		"model":          model,
		"vision_capable": _is_vision_capable() if backend else False,
	}


def should_trigger_automatically(rule_items):
	"""Called by extract_from_file — honours the ai_trigger setting."""
	if not is_enabled():
		return False
	trig = _cfg("ai_trigger", "") or ""
	# Manual-only options (names may drift as the UI evolves — accept both the
	# old "Retry with AI" and the current "Fix text with AI" label).
	if "Retry with AI" in trig or "Fix text with AI" in trig:
		return False
	if trig.startswith("Always"):
		return True
	# Default: "Only when rule-based parser produces < 2 rows"
	return len(rule_items or []) < 2


# --------------------------------------------------------------------------- #
# Prompt construction                                                         #
# --------------------------------------------------------------------------- #


SYSTEM_PROMPT = """You extract line items from a pharmacy supplier invoice OCR dump.

OUTPUT FORMAT — return ONLY this JSON object, no prose, no markdown fences, no <think> tags:
{"items":[{"name":"","pack":"","batch_no":"","expiry":"","mfg_date":"","qty":0,"uom":"","rate":0,"discount_pct":0,"amount":0}]}

FIELD RULES:
- name: medicine name only. Strip serial numbers ("1.", "2)"), strip HSN codes, strip trailing pack/batch/expiry fragments that got merged in.
- pack: "10x10", "Strip of 10", "200ml", etc. Blank if not shown.
- batch_no: alphanumeric batch/lot code. Blank if not shown.
- expiry / mfg_date: YYYY-MM-DD preferred. "Dec 2026" → "2026-12-01". "12/26" → "2026-12-01". "15-12-26" → "2026-12-15". DD/MM/YYYY (Pakistani/Indian default).
- qty: positive number. If OCR shows "10 TBS" put qty=10 and uom="TBS".
- rate: trade/unit price (NOT MRP if both appear — Rate/TP wins over MRP).
- amount: line total. If rate*qty differs from amount by >25% assume the row is misaligned and fix it.
- discount_pct: percentage only, not currency amount.

OCR DEFECT PATTERNS YOU MUST FIX:
1. MERGED CELLS: "PARA 500MG B-A123 12/26 10 50 500" → split into name/batch/expiry/qty/rate/amount.
2. COMMA-AS-DECIMAL: "80,00" is 80.00, not 8000. Treat trailing ",XX" after digits as a decimal point.
3. COLUMN DRIFT: Batch no appearing in the expiry cell, qty in rate cell, etc. — use magnitude sanity (qty is usually <1000, rate is usually 10-5000, amount = qty*rate).
4. HSN JUNK: Pure-numeric "names" like "30042019" are HSN codes, NOT items — drop them.
5. TOTAL ROWS: Rows containing "sub total", "grand total", "payable", "GST", "VAT", "tax", "round off" are NOT items — drop them.
6. GARBLED NAMES: If OCR produced "PARAETAMOL" or "AMOXCILIN" keep it as-is — downstream catalog match is fuzzy.

IF A FIELD IS UNREADABLE, LEAVE IT EMPTY (or 0 for numeric). Do NOT invent values.
IF THERE ARE NO ITEMS, RETURN {"items":[]}. Do not emit totals or headers as items."""


def _trim_raw_text(raw_text, max_lines=40):
	"""
	Shrink the OCR text we send to the model. Most invoice noise (GSTIN lines,
	addresses, thank-you footers, bank details, signatures) has no digits and
	just inflates the prompt → slower inference on CPU-bound Ollama. Keep
	lines that either contain digits (item rows / amounts) or are long enough
	to be headers. Cap at max_lines.
	"""
	lines = (raw_text or "").split("\n")
	if len(lines) <= max_lines:
		return (raw_text or "").strip()
	stop_re = re.compile(
		r"\b(gstin|bank\s+details|ifsc|upi|terms|signature|thank|branch|phone|mobile|email|acc\.?\s*number|place\s+of\s+supply)\b",
		re.I,
	)
	kept = []
	for ln in lines:
		s = ln.strip()
		if not s:
			continue
		if stop_re.search(s):
			continue
		has_digit = any(c.isdigit() for c in s)
		if has_digit or len(s) >= 18:
			kept.append(s)
		if len(kept) >= max_lines:
			break
	return "\n".join(kept) if kept else "\n".join(l.strip() for l in lines[:max_lines] if l.strip())


FEWSHOT_EXAMPLE = """EXAMPLE:
OCR TEXT:
  1 PARACETAMOL 500MG B#A123 EXP 12/26  10  5.00  50.00
  2. AMOXICILLIN 250 (10x10) LOT:BX77 EXP:06-2027 5 TBS 32,00 160,00
  SUB TOTAL                                                 210.00
CORRECT OUTPUT:
{"items":[
  {"name":"PARACETAMOL 500MG","pack":"","batch_no":"A123","expiry":"2026-12-01","mfg_date":"","qty":10,"uom":"","rate":5.00,"discount_pct":0,"amount":50.00},
  {"name":"AMOXICILLIN 250","pack":"10x10","batch_no":"BX77","expiry":"2027-06-01","mfg_date":"","qty":5,"uom":"TBS","rate":32.00,"discount_pct":0,"amount":160.00}
]}"""


def _build_prompt(raw_text, rule_items):
	trimmed = _trim_raw_text(raw_text)
	parts = [SYSTEM_PROMPT, "", FEWSHOT_EXAMPLE, "", "=== OCR TEXT ===", trimmed, ""]
	if rule_items:
		parts.extend([
			"=== PRIOR RULE-BASED ATTEMPT (likely has merged cells / column drift — fix it) ===",
			json.dumps({"items": _slim(rule_items)}, ensure_ascii=False),
			"",
		])
	else:
		parts.append("=== NO PRIOR ATTEMPT — extract items from the OCR text alone ===")
		parts.append("")
	parts.append('Return the corrected JSON now (ONLY the {"items":[...]} object, nothing else):')
	return "\n".join(parts)


def _slim(items):
	"""Keep only canonical fields to shrink prompt."""
	return [{k: it.get(k, "") for k in CANONICAL_FIELDS} for it in (items or [])]


# --------------------------------------------------------------------------- #
# Backend adapters                                                            #
# --------------------------------------------------------------------------- #


def _call_ollama(prompt, timeout=300):
	"""
	Call Ollama /api/generate tuned for small-model CPU inference.

	- timeout=300s accommodates slow CPUs (~8-10 tok/s on qwen3:1.7b Q4). With
	  a trimmed prompt (see _trim_raw_text) and num_predict cap, we expect
	  <120s even on cheap hardware. Timeout is the ceiling, not the target.
	- num_ctx=2048 — invoices need far less than 4K with the trimmed input.
	- num_predict=800 caps output at ~5-8 item rows of JSON.
	- keep_alive=30m parks the model in RAM between calls so subsequent scans
	  skip the cold-load penalty entirely.
	"""
	import socket
	endpoint = _get_endpoint()
	model    = _get_model() or AI_DEFAULT_MODELS["Ollama (Local, Free)"]
	body = json.dumps({
		"model":      model,
		"prompt":     prompt,
		"stream":     False,
		"format":     "json",
		"keep_alive": "30m",
		"options":    {
			"temperature": 0.1,
			"num_ctx":     4096,
			"num_predict": 2048,
		},
	}).encode("utf-8")
	req = urllib.request.Request(
		f"{endpoint}/api/generate",
		data=body,
		headers={"Content-Type": "application/json"},
	)
	try:
		with urllib.request.urlopen(req, timeout=timeout) as resp:
			data = json.loads(resp.read())
	except urllib.error.URLError as e:
		# Timeout surfaces as URLError(reason=timeout) from older Python,
		# TimeoutError from newer — normalise both into an actionable message.
		reason = getattr(e, "reason", e)
		if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
			raise RuntimeError(
				f"Ollama call exceeded {timeout}s. The first scan after a worker restart is slow (model cold-load); "
				f"subsequent scans run from warm memory. If this keeps happening, your CPU may be too slow for "
				f"qwen3:1.7b — consider a paid backend (OpenAI gpt-4o-mini typically responds in 1-3s)."
			)
		raise RuntimeError(f"Ollama unreachable at {endpoint}: {reason}")
	except (socket.timeout, TimeoutError):
		raise RuntimeError(
			f"Ollama call exceeded {timeout}s. The first scan after a worker restart is slow (model cold-load); "
			f"subsequent scans run from warm memory. If this keeps happening, your CPU may be too slow for "
			f"qwen3:1.7b — consider a paid backend (OpenAI gpt-4o-mini typically responds in 1-3s)."
		)
	except Exception as e:
		raise RuntimeError(f"Ollama call failed: {e}")
	return data.get("response", "")


def _call_openai(prompt, timeout=30):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("OpenAI API key missing — set it in Pharmacy Settings")
	try:
		from openai import OpenAI
	except ImportError:
		raise RuntimeError("openai SDK not installed. Run: bench pip install openai")
	client = OpenAI(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["OpenAI"]
	resp = client.chat.completions.create(
		model=model,
		messages=[{"role": "user", "content": prompt}],
		response_format={"type": "json_object"},
		temperature=0.1,
	)
	return resp.choices[0].message.content or ""


def _call_anthropic(prompt, timeout=30):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Anthropic API key missing — set it in Pharmacy Settings")
	try:
		from anthropic import Anthropic
	except ImportError:
		raise RuntimeError("anthropic SDK not installed. Run: bench pip install anthropic")
	client = Anthropic(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["Anthropic"]
	resp = client.messages.create(
		model=model,
		max_tokens=2048,
		temperature=0.1,
		system="Return only JSON matching the requested schema. No prose.",
		messages=[{"role": "user", "content": prompt}],
	)
	return resp.content[0].text if resp.content else ""


def _call_gemini(prompt, timeout=30):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Google Gemini API key missing — set it in Pharmacy Settings")
	try:
		import google.generativeai as genai
	except ImportError:
		raise RuntimeError("google-generativeai SDK not installed. Run: bench pip install google-generativeai")
	genai.configure(api_key=api_key)
	model_name = _get_model() or AI_DEFAULT_MODELS["Google Gemini"]
	model = genai.GenerativeModel(model_name)
	resp = model.generate_content(
		prompt,
		generation_config={
			"temperature": 0.1,
			"response_mime_type": "application/json",
		},
	)
	return resp.text or ""


def _call_backend(prompt):
	backend = _get_backend()
	dispatch = {
		"Ollama (Local, Free)": _call_ollama,
		"OpenAI":               _call_openai,
		"Anthropic":            _call_anthropic,
		"Google Gemini":        _call_gemini,
	}
	fn = dispatch.get(backend)
	if not fn:
		raise RuntimeError(f"Unknown AI backend: {backend!r}")
	return fn(prompt)


# --------------------------------------------------------------------------- #
# Response parsing + normalisation                                            #
# --------------------------------------------------------------------------- #


def _extract_json_object(text):
	"""
	Models sometimes wrap JSON in markdown fences, add preamble, or (for
	qwen3/Deepseek/etc.) emit a <think>...</think> reasoning block before the
	answer. Extract the first {…} block that parses as JSON.
	"""
	if not text:
		return None
	text = text.strip()
	# qwen3 and other "reasoning" models emit a <think>…</think> block before
	# the actual answer. Even with format=json this sometimes slips through
	# when the model fails to close the think tag before the JSON. Drop both
	# complete and dangling think blocks.
	text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
	text = re.sub(r"^<think>.*", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
	# Try direct parse first
	try:
		return json.loads(text)
	except Exception:
		pass
	# Strip markdown fences
	m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
	if m:
		try:
			return json.loads(m.group(1))
		except Exception:
			pass
	# Find the outermost {…} — walk brace depth so an inner "}" string doesn't
	# truncate on us (common when name fields contain JSON-like chars).
	start = text.find("{")
	if start >= 0:
		depth = 0
		for i in range(start, len(text)):
			ch = text[i]
			if ch == "{":
				depth += 1
			elif ch == "}":
				depth -= 1
				if depth == 0:
					try:
						return json.loads(text[start:i + 1])
					except Exception:
						break
		# Fallback: naive outermost span
		end = text.rfind("}")
		if end > start:
			try:
				return json.loads(text[start:end + 1])
			except Exception:
				pass
	# Model emitted a bare array instead of {"items": [...]} — wrap it.
	if text.startswith("["):
		try:
			return {"items": json.loads(text)}
		except Exception:
			pass
	return None


def _pick_items(parsed):
	"""
	Models answer the schema loosely. Accept common alternatives:
	  {items: [...]}, {rows: [...]}, {line_items: [...]},
	  {data: {items: [...]}}, {invoice: {items: [...]}},
	  or the raw list under any single-key dict.
	"""
	if parsed is None:
		return []
	if isinstance(parsed, list):
		return parsed
	if not isinstance(parsed, dict):
		return []
	for k in ("items", "line_items", "lineItems", "rows", "products", "medicines"):
		v = parsed.get(k)
		if isinstance(v, list) and v:
			return v
	for k in ("data", "invoice", "result", "output"):
		sub = parsed.get(k)
		if isinstance(sub, dict):
			nested = _pick_items(sub)
			if nested:
				return nested
	# Last-ditch: a dict with exactly one list value at the top level
	lists = [v for v in parsed.values() if isinstance(v, list)]
	if len(lists) == 1 and lists[0] and isinstance(lists[0][0], dict):
		return lists[0]
	return []


def _to_number(v):
	if v is None or v == "":
		return 0
	try:
		return float(v)
	except (TypeError, ValueError):
		# Try stripping currency/comma
		m = re.search(r"[-+]?\d+(?:[.,]\d+)?", str(v))
		return float(m.group().replace(",", "")) if m else 0


def _normalise_items(raw_items):
	# Lazy import — ocr_purchase imports this module too, so top-level import
	# would create a cycle.
	from pharmacy_pos.pharmacy_pos.api.ocr_purchase import _norm_date
	out = []
	seen = set()
	for it in raw_items or []:
		if not isinstance(it, dict):
			# Accept bare strings as last-ditch (model collapsed schema)
			if isinstance(it, str) and len(it.strip()) >= 2:
				it = {"name": it.strip()}
			else:
				continue
		# Tolerate alternate field keys small models use.
		def pick(*keys):
			for k in keys:
				v = it.get(k)
				if v not in (None, ""):
					return v
			return ""
		name = str(pick("name", "item", "item_name", "product", "description", "particulars") or "").strip()
		if len(name) < 2:
			continue
		qty   = _to_number(pick("qty", "quantity", "pcs", "units"))
		rate  = _to_number(pick("rate", "price", "unit_price", "unitprice", "mrp", "trade_price"))
		amount = _to_number(pick("amount", "total", "line_total", "net_amount", "value"))
		# Derive missing numbers (same policy as the rule parser).
		if qty <= 0 and rate > 0 and amount > 0:
			qty = round(amount / rate, 4)
		if qty <= 0 and amount > 0:
			qty = 1
		if rate == 0 and qty > 0 and amount > 0:
			rate = round(amount / qty, 4)
		if amount == 0 and qty > 0 and rate > 0:
			amount = round(qty * rate, 2)
		# A row with no numeric signal at all is almost certainly noise the
		# model hallucinated from a header line — drop it.
		if qty <= 0 and rate <= 0 and amount <= 0:
			continue
		row = {
			"name":         name,
			"pack":         str(pick("pack", "size", "packing") or "").strip(),
			"batch_no":     str(pick("batch_no", "batch", "lot", "lot_no") or "").strip(),
			# LLMs often return "Dec 2026" or "12/26" for expiry. Normalise to
			# YYYY-MM-DD so the <input type="date"> on the Review step accepts it.
			"expiry":       _norm_date(pick("expiry", "exp", "exp_date", "expiry_date")),
			"mfg_date":     _norm_date(pick("mfg_date", "mfg", "mfd", "manufacture_date")),
			"qty":          qty,
			"uom":          str(pick("uom", "unit") or "").strip(),
			"rate":         rate,
			"discount_pct": _to_number(pick("discount_pct", "discount", "disc")),
			"amount":       amount,
		}
		# Dedupe identical rows (small models repeat themselves under pressure).
		key = (row["name"].lower(), row["batch_no"].lower(), row["qty"], row["amount"])
		if key in seen:
			continue
		seen.add(key)
		out.append(row)
	return out


def _ai_result_is_better(ai_items, rule_items):
	"""
	Should we replace the rule-based items with the AI's? Yes if:
	  * The rule parser produced < 2 rows (it was failing anyway), OR
	  * The AI produced at least as many rows AND fills at least as much
	    column data (batch_no / expiry / pack coverage).

	Prevents the classic small-model failure where qwen3 returns 1-2 vague
	rows and we silently throw away 8 good rule rows.
	"""
	if not ai_items:
		return False
	rule_items = rule_items or []
	if len(rule_items) < 2:
		return True
	if len(ai_items) < len(rule_items):
		return False

	def score(items):
		if not items:
			return 0
		filled = 0
		for it in items:
			for k in ("batch_no", "expiry", "pack", "rate", "amount"):
				v = it.get(k)
				if v not in (None, "", 0, 0.0):
					filled += 1
		return filled / len(items)

	return score(ai_items) >= score(rule_items) - 0.25  # allow small drop


# --------------------------------------------------------------------------- #
# Vision extraction — read the image/PDF directly, skip OCR entirely.         #
# Called by _do_rectify_job when file_url is provided AND the configured      #
# backend/model supports image input.                                         #
# --------------------------------------------------------------------------- #


VISION_SYSTEM_PROMPT = """You are reading a photo or scan of a PHARMACY SUPPLIER INVOICE.
Extract the invoice header AND every line item as JSON.

OUTPUT FORMAT — return ONLY this JSON object, no prose, no markdown fences:
{
  "supplier_name": "",
  "invoice_no": "",
  "invoice_date": "",
  "grand_total": 0,
  "items": [
    {"name":"","pack":"","batch_no":"","expiry":"","mfg_date":"","qty":0,"uom":"","rate":0,"discount_pct":0,"amount":0}
  ]
}

RULES:
- Dates: prefer YYYY-MM-DD. "Dec 2026" → "2026-12-01". DD/MM/YYYY is Pakistani/Indian default.
- name: medicine name ONLY. Do NOT include batch, pack, expiry, or row number.
- batch_no: alphanumeric batch/lot code from the "Batch" / "B.No" / "Lot" column.
- rate: trade/unit price. If both MRP and Rate/TP are shown, use Rate/TP (the lower one).
- amount = qty × rate (within 25% tolerance). If the printed amount violates that, fix qty or rate so it matches.
- SKIP rows that are totals/taxes/GST/VAT/round-off/payable/signature — items only.
- SKIP HSN-code-only rows (pure-numeric "names").
- If a cell is unreadable leave it empty (numbers → 0). Do NOT invent."""

# Vision-capable model hints. For paid backends we assume vision support on
# modern models (OpenAI gpt-4o*, Anthropic claude-3.5+, Gemini 1.5+/2.0+).
# For Ollama we only enable vision when the configured model name clearly
# indicates a multimodal variant (llava, vision, vl, bakllava).
_OLLAMA_VISION_PATTERNS = ("llava", "vision", "vl", "bakllava", "moondream")


def _is_vision_capable():
	backend = _get_backend()
	if not backend:
		return False
	model = _get_model() or ""
	# Prefer explicit catalog flag — it's authoritative for known models.
	cat = _vision_capable_from_catalog(backend, model)
	if cat is not None:
		return cat
	# Unknown model (user typed a custom one). Fall back to heuristics.
	if backend == "Ollama (Local, Free)":
		return any(p in model.lower() for p in _OLLAMA_VISION_PATTERNS)
	if backend == "OpenAI":
		m = model.lower()
		# text-only families: 3.5-turbo, 3.5-instruct
		if "3.5-turbo" in m or "3.5-instruct" in m or m == "gpt-3.5":
			return False
		return True
	if backend == "Anthropic":
		# Claude 2.x and earlier are text-only; Claude 3+ all have vision.
		return "claude-3" in model.lower() or "claude-4" in model.lower() or "haiku-4" in model.lower() or "opus-4" in model.lower() or "sonnet-4" in model.lower()
	if backend == "Google Gemini":
		# Nano models are text-only; everything else has vision.
		return "nano" not in model.lower()
	return False


def _read_image_for_vision(file_url):
	"""Reuse ocr_purchase's file reader so PDFs are flattened to PNG the same way."""
	from pharmacy_pos.pharmacy_pos.api.ocr_purchase import _coerce_image_bytes
	image_bytes, mime = _coerce_image_bytes(file_url)
	return image_bytes, (mime or "image/png")


def _call_openai_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("OpenAI API key missing — set it in Pharmacy Settings")
	try:
		from openai import OpenAI
	except ImportError:
		raise RuntimeError("openai SDK not installed. Run: bench pip install openai")
	client = OpenAI(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["OpenAI"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	resp = client.chat.completions.create(
		model=model,
		messages=[{
			"role": "user",
			"content": [
				{"type": "text", "text": VISION_SYSTEM_PROMPT},
				{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
			],
		}],
		response_format={"type": "json_object"},
		temperature=0.1,
	)
	return resp.choices[0].message.content or ""


def _call_anthropic_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Anthropic API key missing — set it in Pharmacy Settings")
	try:
		from anthropic import Anthropic
	except ImportError:
		raise RuntimeError("anthropic SDK not installed. Run: bench pip install anthropic")
	client = Anthropic(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["Anthropic"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	resp = client.messages.create(
		model=model,
		max_tokens=3072,
		temperature=0.1,
		system="Return only JSON matching the requested schema. No prose.",
		messages=[{
			"role": "user",
			"content": [
				{"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
				{"type": "text",  "text": VISION_SYSTEM_PROMPT},
			],
		}],
	)
	return resp.content[0].text if resp.content else ""


def _call_gemini_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Google Gemini API key missing — set it in Pharmacy Settings")
	try:
		import google.generativeai as genai
	except ImportError:
		raise RuntimeError("google-generativeai SDK not installed. Run: bench pip install google-generativeai")
	genai.configure(api_key=api_key)
	model_name = _get_model() or AI_DEFAULT_MODELS["Google Gemini"]
	model = genai.GenerativeModel(model_name)
	resp = model.generate_content(
		[
			VISION_SYSTEM_PROMPT,
			{"mime_type": mime, "data": image_bytes},
		],
		generation_config={
			"temperature": 0.1,
			"response_mime_type": "application/json",
		},
	)
	return resp.text or ""


def _call_ollama_vision(image_bytes, mime, timeout=600):
	import socket
	endpoint = _get_endpoint()
	model    = _get_model() or AI_DEFAULT_MODELS["Ollama (Local, Free)"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	body = json.dumps({
		"model":      model,
		"prompt":     VISION_SYSTEM_PROMPT,
		"images":     [b64],
		"stream":     False,
		"format":     "json",
		"keep_alive": "30m",
		"options":    {"temperature": 0.1, "num_ctx": 4096, "num_predict": 1500},
	}).encode("utf-8")
	req = urllib.request.Request(
		f"{endpoint}/api/generate", data=body,
		headers={"Content-Type": "application/json"},
	)
	try:
		with urllib.request.urlopen(req, timeout=timeout) as resp:
			data = json.loads(resp.read())
	except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
		raise RuntimeError(f"Ollama vision call failed: {getattr(e, 'reason', e)}")
	except Exception as e:
		raise RuntimeError(f"Ollama vision call failed: {e}")
	return data.get("response", "")


def _call_vision_backend(image_bytes, mime):
	backend = _get_backend()
	dispatch = {
		"OpenAI":               _call_openai_vision,
		"Anthropic":            _call_anthropic_vision,
		"Google Gemini":        _call_gemini_vision,
		"Ollama (Local, Free)": _call_ollama_vision,
	}
	fn = dispatch.get(backend)
	if not fn:
		raise RuntimeError(f"Vision not supported for backend: {backend!r}")
	return fn(image_bytes, mime)


def _normalise_vision_payload(parsed):
	"""Extract header fields + items from the model's JSON. Tolerant to
	common shape drifts: items under 'line_items'/'rows', header under
	'header'/'invoice'."""
	parsed = parsed or {}
	items = _normalise_items(_pick_items(parsed))

	# Header fields can live at top level or under 'header'/'invoice'
	header_src = parsed
	for k in ("header", "invoice"):
		if isinstance(parsed.get(k), dict):
			header_src = {**parsed.get(k, {}), **{kk: vv for kk, vv in parsed.items() if kk != k}}
			break

	def _get(k):
		return str(header_src.get(k, "") or "").strip()

	from pharmacy_pos.pharmacy_pos.api.ocr_purchase import _norm_date
	return {
		"supplier_name": _get("supplier_name") or _get("supplier") or _get("vendor"),
		"invoice_no":    _get("invoice_no") or _get("invoice_number") or _get("bill_no"),
		"invoice_date":  _norm_date(_get("invoice_date") or _get("date") or _get("bill_date")),
		"grand_total":   _to_number(header_src.get("grand_total") or header_src.get("total") or header_src.get("net_total")),
		"items":         items,
	}


def vision_extract(file_url):
	"""
	Run vision-based extraction on the uploaded file. Returns:
	  {supplier_name, invoice_no, invoice_date, grand_total, items, ai_used, info}

	Raises RuntimeError if the backend/model is not vision-capable or the
	call fails. Caller should fall back to OCR+rectify in that case.
	"""
	if not _is_vision_capable():
		raise RuntimeError("Configured AI model does not support image input")

	image_bytes, mime = _read_image_for_vision(file_url)
	raw = _call_vision_backend(image_bytes, mime)
	parsed = _extract_json_object(raw)
	if not parsed:
		raise RuntimeError("Vision model returned no parseable JSON")
	payload = _normalise_vision_payload(parsed)
	if not payload["items"]:
		raise RuntimeError("Vision model returned no valid items")
	payload["ai_used"] = True
	payload["info"]    = f"Vision-extracted by {_get_backend()}"
	return payload


# --------------------------------------------------------------------------- #
# Public entrypoint                                                           #
# --------------------------------------------------------------------------- #


def rectify(raw_text, rule_items):
	"""
	Try to rectify the rule-based parse. If that yields nothing usable,
	fall back to extracting items from raw OCR text alone.

	Returns (items, used_ai, info_string).
	"""
	backend = _get_backend()
	if not backend:
		return list(rule_items or []), False, "AI disabled"

	try:
		# Pass 1 — rectify (model sees raw text + prior attempt)
		prompt = _build_prompt(raw_text, rule_items)
		response = _call_backend(prompt)
		parsed = _extract_json_object(response)
		items = _normalise_items(_pick_items(parsed))
		if _ai_result_is_better(items, rule_items):
			return items, True, f"Rectified by {backend}"

		# Pass 2 — extract from raw text alone (model sees no prior attempt)
		prompt2 = _build_prompt(raw_text, [])
		response2 = _call_backend(prompt2)
		parsed2 = _extract_json_object(response2)
		items2 = _normalise_items(_pick_items(parsed2))
		if _ai_result_is_better(items2, rule_items):
			return items2, True, f"Extracted by {backend} (rectify pass empty)"

		# Neither pass beat the rule parse. Keep rule items but surface why.
		best_ai = max((items, items2), key=len)
		if best_ai:
			return list(rule_items or []), False, (
				f"{backend} returned {len(best_ai)} row(s), rule parse had "
				f"{len(rule_items or [])}; keeping rule parse. Try a bigger model."
			)
		return list(rule_items or []), False, f"{backend} returned no valid items; using rule parse"

	except Exception as e:
		frappe.logger().warning(f"AI rectifier failed: {e}")
		return list(rule_items or []), False, f"AI unavailable: {str(e)[:140]}"


@frappe.whitelist()
def rectify_now(raw_text, rule_items):
	"""Synchronous entry point — kept for backend-internal use only.
	The Review step's 'Retry with AI' button uses start_rectify + get_rectify_result."""
	rule_items = frappe.parse_json(rule_items) if isinstance(rule_items, str) else (rule_items or [])
	if not is_enabled():
		return {
			"items":    list(rule_items),
			"ai_used":  False,
			"info":     "AI backend not configured in Pharmacy Settings",
		}
	items, used, info = rectify(raw_text or "", rule_items)
	return {"items": items, "ai_used": used, "info": info}


# --------------------------------------------------------------------------- #
# Async rectification — avoids blocking the HTTP request for 60-120s on slow  #
# CPU inference. Pattern: start_rectify enqueues, client polls get_result.    #
# --------------------------------------------------------------------------- #

_RECTIFY_CACHE_PREFIX = "ocr_rectify::"


def _rectify_state_set(job_id, state):
	try:
		frappe.cache().set_value(_RECTIFY_CACHE_PREFIX + job_id, json.dumps(state), expires_in_sec=1800)
	except Exception:
		pass


def _rectify_state_get(job_id):
	try:
		raw = frappe.cache().get_value(_RECTIFY_CACHE_PREFIX + job_id)
		if not raw:
			return None
		return json.loads(raw) if isinstance(raw, (str, bytes)) else raw
	except Exception:
		return None


@frappe.whitelist()
def start_rectify(raw_text="", rule_items=None, file_url=""):
	"""
	Kick off AI rectification as a background job. Two modes:

	1. **Full re-run from file** — pass `file_url`. The worker re-OCRs the
	   image/PDF from scratch (force_refresh, no cache), then AI-rectifies
	   the fresh rule-parse. Use this when the first attempt had bad OCR
	   or missed the header entirely.

	2. **Rectify current text** — pass `raw_text` + `rule_items`. Cheaper;
	   skips OCR. Use when the OCR text looks right but item extraction is
	   off (merged cells, dropped columns).

	Returns a job_id the client polls via get_rectify_result.
	"""
	import uuid
	import time
	rule_items = frappe.parse_json(rule_items) if isinstance(rule_items, str) else (rule_items or [])
	if not is_enabled():
		return {"ok": False, "info": "AI backend not configured in Pharmacy Settings"}
	job_id = uuid.uuid4().hex
	mode = "full" if file_url else "text"
	_rectify_state_set(job_id, {
		"running": True, "status": "queued", "mode": mode,
		"started_at": time.time(),
	})
	# NOTE: `job_id` is a reserved keyword-only parameter on frappe.enqueue
	# (used for its own deduplication). Pass our id under a different kwarg
	# so it actually reaches _do_rectify_job.
	frappe.enqueue(
		"pharmacy_pos.pharmacy_pos.api.ai_rectifier._do_rectify_job",
		queue="long", timeout=600, enqueue_after_commit=True,
		job_name=f"pharmacy_pos.ai_rectify::{job_id}",
		rectify_id=job_id, raw_text=raw_text or "", rule_items=rule_items,
		file_url=file_url or "",
	)
	return {"ok": True, "job_id": job_id, "mode": mode}


def _do_rectify_job(rectify_id, raw_text, rule_items, file_url=""):
	job_id = rectify_id
	import time
	initial_strategy = "vision" if (file_url and _is_vision_capable()) else ("re-ocr" if file_url else "text")
	_rectify_state_set(job_id, {
		"running": True, "status": "running",
		"mode":    "full" if file_url else "text",
		"strategy": initial_strategy,
		"started_at": time.time(),
	})
	try:
		payload = None
		items = None
		used  = False
		info  = ""

		# Full-pipeline mode: when we have the original file, try vision first
		# (model reads the image directly, no OCR). If the backend/model isn't
		# vision-capable, or the call fails, fall back to re-OCR + text rectify.
		if file_url:
			vision_tried = False
			if _is_vision_capable():
				vision_tried = True
				try:
					vpayload = vision_extract(file_url)
					payload = {
						"supplier_name": vpayload.get("supplier_name", ""),
						"invoice_no":    vpayload.get("invoice_no", ""),
						"invoice_date":  vpayload.get("invoice_date", ""),
						"grand_total":   vpayload.get("grand_total", 0),
						"items":         vpayload.get("items", []),
						"strategy":      "vision",
					}
					items = payload["items"]
					used  = True
					info  = vpayload.get("info") or f"Vision-extracted by {_get_backend()}"
				except Exception as e:
					# Vision failed → fall through to OCR path. Surface the
					# reason in info so the user can see it if OCR also fails.
					frappe.logger().info(f"Vision extract failed, falling back to OCR: {e}")
					info = f"Vision failed, used OCR fallback: {str(e)[:140]}"
					payload = None

			if payload is None:
				_rectify_state_set(job_id, {
					"running": True, "status": "running",
					"mode": "full", "strategy": "re-ocr",
					"started_at": time.time(),
				})
				try:
					from pharmacy_pos.pharmacy_pos.api import ocr_purchase
					payload = ocr_purchase.extract_from_file(file_url, force_refresh=1)
					raw_text   = payload.get("raw_text") or raw_text
					rule_items = payload.get("items") or rule_items
				except Exception as e:
					# Don't swallow — surface the OCR error. User will see it.
					raise RuntimeError(f"Re-OCR failed: {e}")
				# Still run text rectify on the OCR output below
				items = None

		if items is None:
			ocr_items, used2, info2 = rectify(raw_text, rule_items)
			items = ocr_items
			used  = used2
			# Preserve the vision-failure note if we had one
			info  = f"{info} · {info2}" if info else info2

		result = {
			"running": False, "status": "done",
			"items":   items, "ai_used": used, "info": info,
			"finished_at": time.time(),
		}
		# Carry header fields (supplier, invoice no, date, total) from the
		# re-extracted payload so the UI can refresh the whole Review step,
		# not just the items table.
		if payload:
			for k in ("supplier_name", "invoice_no", "invoice_date", "grand_total",
			          "raw_text", "strategy", "ocr_quality", "ocr_confidence",
			          "header_words", "resolved_supplier", "supplier_overrides_count",
			          "served_from_cache"):
				if k in payload:
					result[k] = payload[k]
			result["full_payload"] = True

		_rectify_state_set(job_id, result)
	except Exception as e:
		_rectify_state_set(job_id, {
			"running": False, "status": "error",
			"items":   list(rule_items or []), "ai_used": False,
			"info":    f"AI call failed: {str(e)[:200]}",
			"finished_at": time.time(),
		})


@frappe.whitelist()
def get_rectify_result(job_id):
	r = _rectify_state_get(job_id)
	if not r:
		return {"running": False, "status": "unknown", "info": "Job not found or expired"}
	return r


# --------------------------------------------------------------------------- #
# Ollama model auto-pull                                                      #
# --------------------------------------------------------------------------- #

_OLLAMA_PULL_CACHE_KEY = "ollama_pull_status"


def _ollama_pull_set(state):
	try:
		frappe.cache().set_value(_OLLAMA_PULL_CACHE_KEY, json.dumps(state), expires_in_sec=3600)
	except Exception:
		pass


def _ollama_pull_get():
	try:
		raw = frappe.cache().get_value(_OLLAMA_PULL_CACHE_KEY)
		if not raw:
			return {"running": False, "status": "idle"}
		return json.loads(raw) if isinstance(raw, (str, bytes)) else raw
	except Exception:
		return {"running": False, "status": "idle"}


@frappe.whitelist()
def pull_ollama_model(model=""):
	"""Enqueue a background job that pulls the specified Ollama model.
	Returns immediately; client polls get_ollama_pull_status()."""
	backend = _get_backend()
	if backend != "Ollama (Local, Free)":
		frappe.throw(_("Ollama is not the active AI backend"))
	model = (model or _get_model() or AI_DEFAULT_MODELS["Ollama (Local, Free)"]).strip()

	# Guard against duplicate enqueues: if a pull for this same model is
	# already in flight, resume polling instead of starting a second job.
	existing = _ollama_pull_get()
	if existing.get("running") and existing.get("model") == model:
		return {"ok": True, "model": model, "status": "already_running"}

	_ollama_pull_set({"running": True, "model": model, "status": "queued", "pct": 0})
	frappe.enqueue(
		"pharmacy_pos.pharmacy_pos.api.ai_rectifier._do_ollama_pull",
		queue="long", timeout=1800, enqueue_after_commit=True,
		job_name=f"pharmacy_pos.ollama_pull::{model}",
		model=model,
	)
	return {"ok": True, "model": model, "status": "queued"}


def _do_ollama_pull(model):
	"""Background worker: stream Ollama's /api/pull and publish progress to cache."""
	endpoint = _get_endpoint()
	body = json.dumps({"name": model, "stream": True}).encode("utf-8")
	last_pct = -1
	try:
		req = urllib.request.Request(
			f"{endpoint}/api/pull", data=body, headers={"Content-Type": "application/json"},
		)
		with urllib.request.urlopen(req, timeout=1800) as resp:
			for raw_line in resp:
				line = raw_line.strip()
				if not line:
					continue
				try:
					msg = json.loads(line)
				except Exception:
					continue
				status    = str(msg.get("status", ""))
				total     = int(msg.get("total", 0) or 0)
				completed = int(msg.get("completed", 0) or 0)
				pct       = int(100 * completed / total) if total else last_pct
				# Only write to cache when state changes meaningfully (reduce cache churn)
				if status.lower().startswith("success") or pct != last_pct:
					_ollama_pull_set({
						"running": True, "model": model, "status": status,
						"pct":       max(0, min(100, pct)),
						"completed": completed, "total": total,
					})
					last_pct = pct
				if status.lower().startswith("success"):
					break
		_ollama_pull_set({"running": False, "model": model, "status": "complete", "pct": 100, "ok": True})
	except urllib.error.URLError as e:
		_ollama_pull_set({"running": False, "model": model, "status": "error", "pct": 0, "ok": False,
		                  "error": f"Ollama unreachable at {endpoint}: {e.reason}"})
	except Exception as e:
		_ollama_pull_set({"running": False, "model": model, "status": "error", "pct": 0, "ok": False,
		                  "error": str(e)[:200]})


@frappe.whitelist()
def get_ollama_pull_status():
	return _ollama_pull_get()


# --------------------------------------------------------------------------- #
# Prescription mode — image or text → {patient, physician, items[]}            #
# Used by ocr_prescription.extract_prescription when the engine mode is        #
# "Always Vision" or Auto-with-weak-Tesseract. Shares the backend dispatch     #
# and JSON extraction with the invoice path above.                             #
# --------------------------------------------------------------------------- #


PRESCRIPTION_SYSTEM_PROMPT = """You are reading a PHARMACY PRESCRIPTION (printed or handwritten).

Extract patient info, physician info, and every prescribed medicine as JSON.

OUTPUT FORMAT — return ONLY this JSON object, no prose, no markdown fences, no <think> tags:
{
  "patient_name": "",
  "patient_age": "",
  "patient_gender": "",
  "doctor_name": "",
  "doctor_reg_no": "",
  "doctor_phone": "",
  "prescription_date": "",
  "items": [
    {
      "name": "",
      "strength": "",
      "form": "",
      "dose_pattern": "",
      "frequency_per_day": 0,
      "duration_days": 0,
      "qty": 0,
      "uom": "",
      "instructions": "",
      "raw_line": ""
    }
  ]
}

FIELD RULES — MEDICINES:
- name: brand or generic medicine name ONLY. Strip "Tab/Cap/Syrup/Inj" prefix into `form`, strip strength into `strength`.
- strength: "500mg", "250mg", "10ml", "1%" etc. Preserve exactly as written.
- form: one of Tablet, Capsule, Syrup, Injection, Drops, Ointment, Cream, Inhaler, Suppository. Blank if unclear.
- dose_pattern: EXACTLY as written — "1+0+1", "1-0-1", "BD", "TDS", "QID", "OD", "HS", "SOS", "2 cap morning", "5ml thrice daily", "every 6 hours".
- frequency_per_day: total doses per 24h derived from dose_pattern. Convert common shorthand:
    OD/once daily=1, BD/BID/twice daily/1+0+1=2, TDS/TID/thrice daily/1+1+1=3, QID/QDS=4, HS=1, SOS=0 (PRN, leave 0).
    For "+" patterns count non-zero slots (e.g. "1+0+1"=2, "1+1+1"=3, "2+2+2"=3).
    For "every N hours" compute 24/N (round).
- duration_days: numeric days of therapy. "5 days"=5, "1 week"=7, "2 weeks"=14, "1 month"=30. Blank → 0.
- qty: units to dispense. If the prescription says "Disp: 20" or "#20" use 20. Otherwise compute qty = frequency_per_day * duration_days * (units_per_dose). For dose patterns like "1+0+1" each slot's number is units_per_dose per slot — e.g. "2+0+2" × 5 days = 4/day × 5 = 20 units. If nothing is given, leave qty=0.
- uom: Tab, Cap, ml, drops, puffs, etc. Blank if unclear.
- instructions: free-text extras — "after food", "before meals", "with water", "empty stomach". Blank if none.
- raw_line: the exact line from the prescription that produced this item (helps the pharmacist verify).

FIELD RULES — PATIENT / PHYSICIAN:
- patient_name: just the name, no "Mr/Mrs/Miss/Patient:".
- patient_age: "28y", "6 months", "3yo" — keep units if present.
- patient_gender: M, F, or blank.
- doctor_name: name only, no "Dr.", no degrees.
- doctor_reg_no: PMDC / medical council registration number if visible.
- doctor_phone: digits-only or +XX format phone, blank if not visible.
- prescription_date: YYYY-MM-DD if parseable, else blank.

HANDWRITING: if a word is ambiguous, pick the most plausible pharmacy medicine spelling (common generics: Panadol, Augmentin, Brufen, Flagyl, Risek, Nexum, Ventolin). If a number is unreadable leave it 0 — do NOT guess qty/duration.
IF THE IMAGE IS NOT A PRESCRIPTION, return {"items":[]} with empty fields. Do NOT invent."""


def _call_openai_rx_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("OpenAI API key missing — set it in Pharmacy Settings")
	try:
		from openai import OpenAI
	except ImportError:
		raise RuntimeError("openai SDK not installed. Run: bench pip install openai")
	client = OpenAI(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["OpenAI"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	resp = client.chat.completions.create(
		model=model,
		messages=[{
			"role": "user",
			"content": [
				{"type": "text", "text": PRESCRIPTION_SYSTEM_PROMPT},
				{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
			],
		}],
		response_format={"type": "json_object"},
		temperature=0.1,
	)
	return resp.choices[0].message.content or ""


def _call_anthropic_rx_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Anthropic API key missing — set it in Pharmacy Settings")
	try:
		from anthropic import Anthropic
	except ImportError:
		raise RuntimeError("anthropic SDK not installed. Run: bench pip install anthropic")
	client = Anthropic(api_key=api_key, timeout=timeout)
	model  = _get_model() or AI_DEFAULT_MODELS["Anthropic"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	resp = client.messages.create(
		model=model,
		max_tokens=3072,
		temperature=0.1,
		system="Return only JSON matching the requested schema. No prose.",
		messages=[{
			"role": "user",
			"content": [
				{"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
				{"type": "text",  "text": PRESCRIPTION_SYSTEM_PROMPT},
			],
		}],
	)
	return resp.content[0].text if resp.content else ""


def _call_gemini_rx_vision(image_bytes, mime, timeout=120):
	api_key = _get_api_key()
	if not api_key:
		raise RuntimeError("Google Gemini API key missing — set it in Pharmacy Settings")
	try:
		import google.generativeai as genai
	except ImportError:
		raise RuntimeError("google-generativeai SDK not installed. Run: bench pip install google-generativeai")
	genai.configure(api_key=api_key)
	model_name = _get_model() or AI_DEFAULT_MODELS["Google Gemini"]
	model = genai.GenerativeModel(model_name)
	resp = model.generate_content(
		[
			PRESCRIPTION_SYSTEM_PROMPT,
			{"mime_type": mime, "data": image_bytes},
		],
		generation_config={
			"temperature": 0.1,
			"response_mime_type": "application/json",
		},
	)
	return resp.text or ""


def _call_ollama_rx_vision(image_bytes, mime, timeout=600):
	import socket
	endpoint = _get_endpoint()
	model    = _get_model() or AI_DEFAULT_MODELS["Ollama (Local, Free)"]
	b64 = base64.b64encode(image_bytes).decode("ascii")
	body = json.dumps({
		"model":      model,
		"prompt":     PRESCRIPTION_SYSTEM_PROMPT,
		"images":     [b64],
		"stream":     False,
		"format":     "json",
		"keep_alive": "30m",
		"options":    {"temperature": 0.1, "num_ctx": 4096, "num_predict": 1500},
	}).encode("utf-8")
	req = urllib.request.Request(
		f"{endpoint}/api/generate", data=body,
		headers={"Content-Type": "application/json"},
	)
	try:
		with urllib.request.urlopen(req, timeout=timeout) as resp:
			data = json.loads(resp.read())
	except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
		raise RuntimeError(f"Ollama vision call failed: {getattr(e, 'reason', e)}")
	except Exception as e:
		raise RuntimeError(f"Ollama vision call failed: {e}")
	return data.get("response", "")


def _call_rx_vision_backend(image_bytes, mime):
	backend = _get_backend()
	dispatch = {
		"OpenAI":               _call_openai_rx_vision,
		"Anthropic":            _call_anthropic_rx_vision,
		"Google Gemini":        _call_gemini_rx_vision,
		"Ollama (Local, Free)": _call_ollama_rx_vision,
	}
	fn = dispatch.get(backend)
	if not fn:
		raise RuntimeError(f"Vision not supported for backend: {backend!r}")
	return fn(image_bytes, mime)


def _call_rx_text_backend(prompt):
	"""Text-only backend call for prescription rectification from Tesseract OCR text."""
	backend = _get_backend()
	dispatch = {
		"Ollama (Local, Free)": _call_ollama,
		"OpenAI":               _call_openai,
		"Anthropic":            _call_anthropic,
		"Google Gemini":        _call_gemini,
	}
	fn = dispatch.get(backend)
	if not fn:
		raise RuntimeError(f"Unknown AI backend: {backend!r}")
	return fn(prompt)


def _normalise_prescription(parsed):
	"""Normalise the model's prescription JSON. Tolerant to schema drift."""
	from pharmacy_pos.pharmacy_pos.api.ocr_purchase import _norm_date

	parsed = parsed or {}
	# Some models wrap the whole thing under 'prescription' or 'data'
	for k in ("prescription", "data", "result"):
		if isinstance(parsed.get(k), dict):
			parsed = parsed[k]
			break

	def _s(k, *alts):
		for key in (k, *alts):
			v = parsed.get(key)
			if v not in (None, ""):
				return str(v).strip()
		return ""

	raw_items = []
	for k in ("items", "medicines", "medications", "drugs", "rx", "prescriptions"):
		v = parsed.get(k)
		if isinstance(v, list):
			raw_items = v
			break

	items = []
	seen = set()
	for it in raw_items or []:
		if not isinstance(it, dict):
			if isinstance(it, str) and len(it.strip()) >= 2:
				it = {"name": it.strip()}
			else:
				continue

		def pick(*keys):
			for key in keys:
				v = it.get(key)
				if v not in (None, ""):
					return v
			return ""

		name = str(pick("name", "medicine", "drug", "product") or "").strip()
		if len(name) < 2:
			continue
		freq = _to_number(pick("frequency_per_day", "frequency", "freq_per_day", "times_per_day"))
		dur  = _to_number(pick("duration_days", "duration", "days"))
		qty  = _to_number(pick("qty", "quantity", "dispense", "dispense_qty"))
		row = {
			"name":              name,
			"strength":          str(pick("strength", "dose", "dosage_strength") or "").strip(),
			"form":              str(pick("form", "dosage_form", "type") or "").strip(),
			"dose_pattern":      str(pick("dose_pattern", "sig", "pattern", "regimen") or "").strip(),
			"frequency_per_day": freq,
			"duration_days":     dur,
			"qty":               qty,
			"uom":               str(pick("uom", "unit") or "").strip(),
			"instructions":      str(pick("instructions", "notes", "remarks", "advice") or "").strip(),
			"raw_line":          str(pick("raw_line", "source", "line") or "").strip(),
		}
		# Dedupe repeated rows (small models repeat under pressure).
		key = (row["name"].lower(), row["strength"].lower(), row["dose_pattern"].lower())
		if key in seen:
			continue
		seen.add(key)
		items.append(row)

	return {
		"patient_name":      _s("patient_name", "patient", "name"),
		"patient_age":       _s("patient_age", "age"),
		"patient_gender":    _s("patient_gender", "gender", "sex"),
		"doctor_name":       _s("doctor_name", "physician", "doctor", "prescriber"),
		"doctor_reg_no":     _s("doctor_reg_no", "reg_no", "pmdc", "registration_no", "license"),
		"doctor_phone":      _s("doctor_phone", "phone", "contact", "mobile"),
		"prescription_date": _norm_date(_s("prescription_date", "date", "rx_date")),
		"items":             items,
	}


def rx_vision_extract(file_url):
	"""
	Run vision-based prescription extraction. Returns the normalised payload.
	Raises RuntimeError if the backend is not vision-capable or the call fails.
	"""
	if not _is_vision_capable():
		raise RuntimeError("Configured AI model does not support image input")

	image_bytes, mime = _read_image_for_vision(file_url)
	raw = _call_rx_vision_backend(image_bytes, mime)
	parsed = _extract_json_object(raw)
	if not parsed:
		raise RuntimeError("Vision model returned no parseable JSON")
	payload = _normalise_prescription(parsed)
	payload["engine_used"] = f"Vision ({_get_backend()})"
	return payload


def rx_text_rectify(raw_text):
	"""
	Text-only prescription extraction from Tesseract OCR output.
	Used when Tesseract found enough text but we still want LLM structuring,
	or when Vision isn't available.
	"""
	backend = _get_backend()
	if not backend:
		raise RuntimeError("No AI backend configured")
	prompt = (
		PRESCRIPTION_SYSTEM_PROMPT
		+ "\n\n=== OCR TEXT ===\n"
		+ (raw_text or "").strip()
		+ '\n\nReturn the JSON object now (ONLY the object, nothing else):'
	)
	raw = _call_rx_text_backend(prompt)
	parsed = _extract_json_object(raw)
	if not parsed:
		raise RuntimeError("AI model returned no parseable JSON")
	payload = _normalise_prescription(parsed)
	payload["engine_used"] = f"Text ({backend})"
	return payload


@frappe.whitelist()
def probe_backend():
	"""Lightweight connectivity check — called from the Settings page."""
	backend = _get_backend()
	if not backend:
		return {"ok": False, "backend": "", "info": "No AI backend selected"}
	try:
		if backend == "Ollama (Local, Free)":
			with urllib.request.urlopen(f"{_get_endpoint()}/api/tags", timeout=5) as r:
				data = json.loads(r.read())
				names = [m.get("name", "") for m in data.get("models", [])]
				wanted = _get_model() or AI_DEFAULT_MODELS[backend]
				if not any(n == wanted or n.startswith(wanted.split(":")[0] + ":") for n in names):
					return {
						"ok": False, "backend": backend,
						"needs_pull": True, "model": wanted,
						"info": f"Ollama reachable, but model '{wanted}' not pulled. Pulling automatically…",
					}
			# Warm-up: force Ollama to load the model into RAM so the user's first
			# real scan isn't the one paying the 10-15s cold-load penalty.
			# Combined with keep_alive=30m on the actual call, this makes repeat
			# scans within 30 min of the probe comfortably fast.
			warmed = False
			try:
				warmup_body = json.dumps({
					"model": wanted, "prompt": "ok", "stream": False,
					"keep_alive": "30m",
					"options": {"num_predict": 1, "temperature": 0},
				}).encode()
				warmup_req = urllib.request.Request(
					f"{_get_endpoint()}/api/generate", data=warmup_body,
					headers={"Content-Type": "application/json"},
				)
				urllib.request.urlopen(warmup_req, timeout=120).read()
				warmed = True
			except Exception:
				warmed = False  # non-fatal; scan path will still work, just cold
			suffix = " + warmed into RAM" if warmed else " (warm-up failed; first scan will be slow)"
			return {"ok": True, "backend": backend, "info": f"Ollama OK — model '{wanted}' loaded{suffix}"}
		# For paid backends, just do a tiny prompt and see if we get JSON back
		resp = _call_backend('Return exactly this JSON and nothing else: {"ok": true}')
		parsed = _extract_json_object(resp)
		if parsed and parsed.get("ok"):
			return {"ok": True, "backend": backend, "info": f"{backend} OK"}
		return {"ok": False, "backend": backend, "info": f"{backend} responded but not in expected format"}
	except Exception as e:
		return {"ok": False, "backend": backend, "info": str(e)[:200]}
