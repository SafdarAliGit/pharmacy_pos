"""
OCR Common — engine-agnostic helpers shared by purchase OCR and POS /
prescription OCR.

Contains:
  * File reading + PDF→PNG rasterisation
  * OpenCV preprocessing (upscale, deskew, binarise)
  * Tesseract word extraction + line reconstruction
  * Dependency installer (pip + OS packages)
  * Settings accessors for engine-level config
  * Lightweight whitelisted endpoints used by both wizards
    (preview_file, find_existing_file, install_ocr_requirements,
    get_install_status)

ocr_purchase.py and ocr_prescription.py both import from this module. The
whitelisted endpoints here are mirrored as thin wrappers in ocr_purchase.py
so the frontend's existing API paths keep working — call either path, same
behaviour.
"""

import importlib.util
import io
import mimetypes
import shutil
import subprocess
import sys

import frappe
from frappe import _
from frappe.utils import cint


# --------------------------------------------------------------------------- #
# Settings accessors                                                          #
# --------------------------------------------------------------------------- #


def _settings():
	try:
		return frappe.get_single("Pharmacy Settings")
	except Exception:
		return None


def is_purchase_ocr_enabled():
	s = _settings()
	return bool(s and getattr(s, "enable_ocr", 0))


def is_pos_ocr_enabled():
	s = _settings()
	return bool(s and getattr(s, "enable_pos_ocr", 0))


def get_lang():
	s = _settings()
	return (s and (getattr(s, "ocr_language", "") or "").strip()) or "eng"


def get_preprocess():
	s = _settings()
	return bool(s and getattr(s, "ocr_preprocess", 1))


def get_min_conf():
	s = _settings()
	return cint(s and getattr(s, "ocr_min_confidence", 40)) or 40


def get_default_warehouse():
	s = _settings()
	return (s and getattr(s, "default_warehouse", "")) or ""


def get_company():
	s = _settings()
	if s and getattr(s, "company", ""):
		return s.company
	return frappe.db.get_single_value("Global Defaults", "default_company") or ""


def get_pos_ocr_engine_mode():
	"""Returns 'Auto' | 'Always Tesseract' | 'Always Vision'. Default: Auto."""
	s = _settings()
	return (s and (getattr(s, "pos_ocr_engine_mode", "") or "").strip()) or "Auto"


# --------------------------------------------------------------------------- #
# File reading + PDF conversion                                               #
# --------------------------------------------------------------------------- #


def read_file_bytes(file_url):
	if not file_url:
		frappe.throw(_("No file provided"))
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	content = file_doc.get_content()
	if not isinstance(content, (bytes, bytearray)):
		content = str(content).encode("utf-8", errors="ignore")
	return bytes(content), file_doc.file_name or "upload"


def mime_for(filename, data):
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


def pdf_to_image_bytes(pdf_bytes):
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


def coerce_image_bytes(file_url):
	data, fname = read_file_bytes(file_url)
	mime = mime_for(fname, data)
	if mime == "application/pdf":
		return pdf_to_image_bytes(data), "image/png"
	if not mime.startswith("image/"):
		frappe.throw(_("Unsupported file type: {0}. Upload an image or PDF.").format(mime))
	return data, mime


# --------------------------------------------------------------------------- #
# Image preprocessing (OpenCV)                                                #
# --------------------------------------------------------------------------- #


def preprocess(image_bytes):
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
	if min(h, w) < 1600:
		scale = 1600.0 / min(h, w)
		img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)

	gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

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

	bw = cv2.adaptiveThreshold(
		gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
		cv2.THRESH_BINARY, 31, 15,
	)
	bw = cv2.medianBlur(bw, 3)

	ok, buf = cv2.imencode(".png", bw)
	return buf.tobytes() if ok else image_bytes


# --------------------------------------------------------------------------- #
# Tesseract word extraction + line reconstruction                             #
# --------------------------------------------------------------------------- #


def ocr_words(image_bytes, lang):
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

	min_conf = get_min_conf()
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


def group_lines(words):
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


def avg_confidence(words):
	confs = [w.get("conf", -1) for w in (words or []) if w.get("conf", -1) >= 0]
	return round(sum(confs) / len(confs), 1) if confs else 0


# --------------------------------------------------------------------------- #
# Config / probe                                                              #
# --------------------------------------------------------------------------- #


def ocr_engine_info():
	"""Probe which OCR libraries are importable + the Tesseract binary version.
	Used by both get_ocr_config (purchase) and get_pos_ocr_config (prescription).
	"""
	info = {
		"engine":            "Tesseract (local)",
		"language":          get_lang(),
		"preprocess":        get_preprocess(),
		"has_tesseract":     False,
		"has_opencv":        False,
		"has_pdf":           False,
		"has_rapidfuzz":     False,
		"tesseract_version": "",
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


# --------------------------------------------------------------------------- #
# Dependency auto-installer                                                   #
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
	"pdftoppm": {
		"apt":  "poppler-utils",
		"dnf":  "poppler-utils",
		"yum":  "poppler-utils",
		"brew": "poppler",
		"zypper": "poppler-tools",
		"pacman": "poppler",
	},
}


def module_available(mod_name):
	try:
		return importlib.util.find_spec(mod_name) is not None
	except (ImportError, ValueError):
		return False


def _detect_pkg_manager():
	for name, cmd, needs_sudo in (
		("apt",    ["apt-get", "install", "-y"], True),
		("dnf",    ["dnf", "install", "-y"],     True),
		("yum",    ["yum", "install", "-y"],     True),
		("zypper", ["zypper", "-n", "install"],  True),
		("pacman", ["pacman", "-S", "--noconfirm"], True),
		("brew",   ["brew", "install"],          False),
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
	cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", pkg]
	try:
		proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
	except subprocess.TimeoutExpired:
		return False, f"$ {' '.join(cmd)}\nTIMEOUT after {timeout}s"
	ok = proc.returncode == 0
	log = f"$ {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}".strip()
	return ok, log


def _os_install(pkgs, pm_name, pm_base, use_sudo, timeout=900):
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


def run_install(allow_os=True):
	"""Core install logic shared by the whitelisted endpoint and setup hooks."""
	result = {
		"python": {"installed": [], "already": [], "failed": [], "log": ""},
		"system": {"installed": [], "already": [], "failed": [], "log": "",
		           "needs_manual": False, "manual_cmd": "", "pm": ""},
	}
	logs = []

	for pip_name, mod_name in PIP_PACKAGES:
		if module_available(mod_name):
			result["python"]["already"].append(pip_name)
			continue
		ok, log = _pip_install(pip_name)
		logs.append(log)
		if ok:
			importlib.invalidate_caches()
			result["python"]["installed"].append(pip_name)
		else:
			result["python"]["failed"].append(pip_name)
	result["python"]["log"] = "\n\n".join(logs)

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
		pkg_list = " ".join(OS_PACKAGES[b].get("apt", b) for b in missing_bins)
		result["system"]["failed"]       = missing_bins
		result["system"]["needs_manual"] = True
		result["system"]["manual_cmd"]   = f"<install these packages via your OS package manager>: {pkg_list}"
		return result

	use_sudo = needs_sudo and _passwordless_sudo_ok()
	pkgs = [OS_PACKAGES[b][pm_name] for b in missing_bins if pm_name in OS_PACKAGES[b]]

	if needs_sudo and not use_sudo:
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


def deps_satisfied():
	"""True iff Tesseract + the minimal Python stack is usable."""
	return bool(
		shutil.which("tesseract")
		and module_available("pytesseract")
		and module_available("PIL")
	)


def manual_install_cmd():
	"""Return a copy-pasteable shell command to install everything manually."""
	pm_name, pm_base, needs_sudo = _detect_pkg_manager()
	if not pm_name:
		return "sudo apt-get install -y tesseract-ocr poppler-utils"
	pkgs = [OS_PACKAGES[b][pm_name] for b in OS_PACKAGES if pm_name in OS_PACKAGES[b]]
	prefix = "sudo " if needs_sudo else ""
	return prefix + " ".join(pm_base + pkgs)


def ensure_deps_or_install(blocking=True):
	"""Just-in-time dep check. Installs anything missing; raises a clear error
	(with the exact manual command) if OS packages can't be installed
	automatically (passwordless sudo not configured)."""
	if deps_satisfied():
		return

	if not blocking:
		frappe.throw(_("OCR dependencies are not installed."))

	_set_status("running", triggered_by="auto-before-scan")
	try:
		res = run_install(allow_os=True)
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

	if deps_satisfied():
		return

	cmd = res["system"].get("manual_cmd") or manual_install_cmd()
	frappe.throw(
		"[OCR_NEEDS_MANUAL_INSTALL] "
		"Tesseract OCR engine is not installed on this server and could "
		"not be installed automatically (passwordless sudo is not "
		"available or the package manager rejected the request). "
		"Run this on the server as root, then retry the scan: "
		+ cmd
	)


# --------------------------------------------------------------------------- #
# Install status (shared between purchase + POS wizards)                      #
# --------------------------------------------------------------------------- #


_INSTALL_STATUS_KEY = "pharmacy_pos::ocr_install_status"


def _set_status(state, **extra):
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


@frappe.whitelist()
def install_ocr_requirements():
	"""Install missing OCR dependencies. Only System Manager / Pharmacy Owner."""
	roles = set(frappe.get_roles())
	if not roles & {"System Manager", "Pharmacy Owner", "Administrator"}:
		frappe.throw(_("Only System Manager or Pharmacy Owner can install OCR dependencies."))
	return run_install(allow_os=True)


def run_background_install(triggered_by=None):
	"""Entry point for frappe.enqueue — never raises."""
	_set_status("running", triggered_by=triggered_by or "")
	try:
		res = run_install(allow_os=True)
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
	"""Best-effort invocation from setup.after_install / after_migrate. Never raises."""
	try:
		res = run_install(allow_os=True)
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


# --------------------------------------------------------------------------- #
# File preview + content-hash dedup (used by both wizards)                    #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def preview_file(file_url):
	"""Return a base64-encoded PNG data URL for the uploaded file."""
	import base64
	data, mime = coerce_image_bytes(file_url)
	return {
		"data_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
		"mime":     mime,
	}


@frappe.whitelist()
def find_existing_file(content_hash):
	"""Dedup — skip re-uploading the same image/PDF."""
	content_hash = (content_hash or "").strip().lower()
	if not content_hash:
		return {"file_url": ""}
	name = frappe.db.get_value("File", {"content_hash": content_hash}, "file_url")
	return {"file_url": name or ""}
