"""
AI Rectifier — post-processes rule-based OCR output into clean line items.

Called from ocr_purchase.extract_from_file when:
  (a) ai_backend is configured in Pharmacy Settings, AND
  (b) ai_trigger condition is met (default: rule parse returned <2 rows).

Also exposed directly via rectify_now() for the Review step's "Retry with AI" button.

Strategy:
  1. Rectify-first — give the model the raw OCR text AND the rule-based attempt.
     Ask it to fix merged cells, reassign tokens, fill missing batch/expiry.
  2. Extract-fallback — if rectify returns no valid items, we fall back to
     pure extraction (model sees only raw text, builds items from scratch).

All backends return a JSON object: {"items": [{name, pack, batch_no, expiry, mfg_date, qty, uom, rate, discount_pct, amount}, ...]}

Credentials are read from the encrypted Password fields on Pharmacy Settings.
"""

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
	"Ollama (Local, Free)": "qwen3:1.7b",
	"OpenAI":               "gpt-4o-mini",
	"Anthropic":            "claude-3-5-haiku-latest",
	"Google Gemini":        "gemini-2.0-flash",
}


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


def should_trigger_automatically(rule_items):
	"""Called by extract_from_file — honours the ai_trigger setting."""
	if not is_enabled():
		return False
	trig = _cfg("ai_trigger", "") or ""
	if "Retry with AI" in trig:
		return False  # manual only
	if trig.startswith("Always"):
		return True
	# Default: "Only when rule-based parser produces < 2 rows"
	return len(rule_items or []) < 2


# --------------------------------------------------------------------------- #
# Prompt construction                                                         #
# --------------------------------------------------------------------------- #


SYSTEM_PROMPT = (
	"You are a pharmacy invoice parser. You receive OCR text from a supplier invoice and must extract the line items as JSON."
	" Each item has these fields: name (string), pack (string), batch_no (string), expiry (string in DD-MM-YYYY or YYYY-MM-DD or empty),"
	" mfg_date (string or empty), qty (number), uom (string), rate (number), discount_pct (number), amount (number)."
	" Use the OCR text as the source of truth. Fix any merged cells or misaligned columns from a prior attempt."
	" Return ONLY a JSON object of this shape: {\"items\": [...]}. No prose, no markdown fence."
)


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


def _build_prompt(raw_text, rule_items):
	trimmed = _trim_raw_text(raw_text)
	parts = [SYSTEM_PROMPT, "", "=== OCR TEXT ===", trimmed, ""]
	if rule_items:
		parts.extend([
			"=== PRIOR ATTEMPT (may contain merged cells — fix these) ===",
			json.dumps({"items": _slim(rule_items)}, ensure_ascii=False),
			"",
		])
	else:
		parts.append("=== NO PRIOR ATTEMPT — extract items from the OCR text alone ===")
		parts.append("")
	parts.append("Return the corrected JSON now:")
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
			"num_ctx":     2048,
			"num_predict": 800,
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
	Models sometimes wrap JSON in markdown fences or add preamble. Extract the
	first {…} block that parses as JSON.
	"""
	if not text:
		return None
	text = text.strip()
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
	# Find the outermost {…}
	start = text.find("{")
	end   = text.rfind("}")
	if start >= 0 and end > start:
		try:
			return json.loads(text[start:end + 1])
		except Exception:
			pass
	return None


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
	out = []
	for it in raw_items or []:
		if not isinstance(it, dict):
			continue
		name = str(it.get("name") or "").strip()
		if len(name) < 2:
			continue
		out.append({
			"name":         name,
			"pack":         str(it.get("pack") or "").strip(),
			"batch_no":     str(it.get("batch_no") or "").strip(),
			"expiry":       str(it.get("expiry") or "").strip(),
			"mfg_date":     str(it.get("mfg_date") or "").strip(),
			"qty":          _to_number(it.get("qty")),
			"uom":          str(it.get("uom") or "").strip(),
			"rate":         _to_number(it.get("rate")),
			"discount_pct": _to_number(it.get("discount_pct")),
			"amount":       _to_number(it.get("amount")),
		})
	return out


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
		items = _normalise_items((parsed or {}).get("items"))
		if items:
			return items, True, f"Rectified by {backend}"

		# Pass 2 — extract from raw text alone (model sees no prior attempt)
		prompt2 = _build_prompt(raw_text, [])
		response2 = _call_backend(prompt2)
		parsed2 = _extract_json_object(response2)
		items2 = _normalise_items((parsed2 or {}).get("items"))
		if items2:
			return items2, True, f"Extracted by {backend} (rectify pass empty)"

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
def start_rectify(raw_text, rule_items):
	"""Kick off AI rectification as a background job. Returns a job_id the
	client polls via get_rectify_result until the status flips to done/error."""
	import uuid
	import time
	rule_items = frappe.parse_json(rule_items) if isinstance(rule_items, str) else (rule_items or [])
	if not is_enabled():
		return {"ok": False, "info": "AI backend not configured in Pharmacy Settings"}
	job_id = uuid.uuid4().hex
	_rectify_state_set(job_id, {
		"running": True, "status": "queued",
		"started_at": time.time(),
	})
	frappe.enqueue(
		"pharmacy_pos.pharmacy_pos.api.ai_rectifier._do_rectify_job",
		queue="long", timeout=600, enqueue_after_commit=True,
		job_name=f"pharmacy_pos.ai_rectify::{job_id}",
		job_id=job_id, raw_text=raw_text or "", rule_items=rule_items,
	)
	return {"ok": True, "job_id": job_id}


def _do_rectify_job(job_id, raw_text, rule_items):
	import time
	_rectify_state_set(job_id, {
		"running": True, "status": "running",
		"started_at": time.time(),
	})
	try:
		items, used, info = rectify(raw_text, rule_items)
		_rectify_state_set(job_id, {
			"running": False, "status": "done",
			"items":   items, "ai_used": used, "info": info,
			"finished_at": time.time(),
		})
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
