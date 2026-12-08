import csv
import io
import frappe
from frappe import _
from frappe.utils import cint, flt


@frappe.whitelist()
def get_settings():
	"""Return full Pharmacy Settings for the settings page."""
	s = frappe.get_single("Pharmacy Settings")
	return {
		"pharmacy_name":          s.pharmacy_name or "",
		"tagline":                s.tagline or "",
		"pharmacy_logo":          s.pharmacy_logo or "",
		"enable_pick_desk":           bool(s.enable_pick_desk),
		"enable_review_desk":         bool(s.enable_review_desk),
		"allow_review_qty_update":    bool(getattr(s, 'allow_review_qty_update', False)),
		"enable_handover_desk":       bool(s.enable_handover_desk),
		"payment_collection_desk":s.payment_collection_desk or "POS",
		"default_warehouse":      s.default_warehouse or "",
		"default_price_list":     s.default_price_list or "",
		"default_pos_profile":    getattr(s, 'default_pos_profile', '') or "",
		"default_customer":       s.default_customer or "",
		"currency_symbol":        s.currency_symbol or "₨",
		"items_per_page":         cint(s.items_per_page) or 20,
		"pos_session_timeout":    cint(s.pos_session_timeout) or 480,
		"show_stock_level":       bool(s.show_stock_level if hasattr(s, "show_stock_level") else True),
		"enable_tax":              bool(getattr(s, 'enable_tax', False)),
		"tax_rate":                flt(getattr(s, 'tax_rate', 0)),
		"tax_account":             getattr(s, 'tax_account', '') or '',
		"selling_price_source":    getattr(s, 'selling_price_source', '') or 'Price List',
		"buying_price_source":     getattr(s, 'buying_price_source', '') or 'Price List',
		"low_stock_threshold":     cint(getattr(s, 'low_stock_threshold', 10)) or 10,
		"expiry_alert_days":       cint(getattr(s, 'expiry_alert_days', 30)) or 30,
		"enable_receipt_printing": bool(getattr(s, 'enable_receipt_printing', False)),
		"receipt_header":          getattr(s, 'receipt_header', '') or '',
		"receipt_footer":          getattr(s, 'receipt_footer', '') or '',
		"receipt_width_mm":        cint(getattr(s, 'receipt_width_mm', 80)) or 80,
		"batch_selection_mode":    getattr(s, 'batch_selection_mode', 'Manual') or 'Manual',
		"date_format":             getattr(s, 'date_format', 'DD-MM-YYYY') or 'DD-MM-YYYY',
		"enable_ocr":              bool(getattr(s, 'enable_ocr', False)),
		"ocr_language":            getattr(s, 'ocr_language', '') or 'eng',
		"ocr_preprocess":          bool(getattr(s, 'ocr_preprocess', True)),
		"ocr_default_doctype":     getattr(s, 'ocr_default_doctype', '') or 'Purchase Invoice',
		"ocr_min_confidence":      cint(getattr(s, 'ocr_min_confidence', 40)) or 40,
		"ocr_column_keywords":     getattr(s, 'ocr_column_keywords', '') or '',
		"ocr_engine":              getattr(s, 'ocr_engine', '') or 'Tesseract (Local, Free)',
		"ocr_cloud_region":        getattr(s, 'ocr_cloud_region', '') or '',
		# Password fields: never echo the key; just a boolean indicating whether one is set
		"ocr_cloud_api_key_set":   bool(_has_password(s.name, 'ocr_cloud_api_key')),
		"ai_backend":              getattr(s, 'ai_backend', '') or 'Ollama (Local, Free)',
		"ai_model":                getattr(s, 'ai_model', '') or 'qwen3:1.7b',
		"ai_endpoint":             getattr(s, 'ai_endpoint', '') or 'http://localhost:11434',
		"ai_trigger":              getattr(s, 'ai_trigger', '') or 'Only when rule-based parser produces < 2 rows',
		"ai_api_key_set":          bool(_has_password(s.name, 'ai_api_key')),
		# Prescription OCR (POS)
		"enable_pos_ocr":          bool(getattr(s, 'enable_pos_ocr', False)),
		"pos_ocr_engine_mode":     getattr(s, 'pos_ocr_engine_mode', '') or 'Auto',
		# Cash management (Phase 2)
		"cash_safe_account":              getattr(s, 'cash_safe_account', '') or '',
		"max_cash_variance":              flt(getattr(s, 'max_cash_variance', 0) or 0),
		"cash_drop_approval_threshold":   flt(getattr(s, 'cash_drop_approval_threshold', 0) or 0),
		"cash_pickup_approval_threshold": flt(getattr(s, 'cash_pickup_approval_threshold', 0) or 0),
		"pickup_destinations": [
			{"label": d.label, "account": d.account}
			for d in (s.pickup_destinations or []) if d.label and d.account
		],
	}


def _has_password(docname, fieldname):
	"""Return True if a Password field has a stored value — without decrypting it."""
	try:
		from frappe.utils.password import get_decrypted_password
		return bool(get_decrypted_password("Pharmacy Settings", docname, fieldname, raise_exception=False))
	except Exception:
		return False


@frappe.whitelist()
def list_accounts(search="", account_type="", limit=100):
	"""List non-group active accounts (across companies) for Pharmacy Settings dropdowns.
	Readable by anyone who can read Pharmacy Settings; no permission gate beyond login.
	"""
	filters = {"is_group": 0, "disabled": 0}
	if account_type:
		filters["account_type"] = account_type
	if search:
		filters["name"] = ["like", f"%{search}%"]
	return frappe.get_all(
		"Account",
		filters=filters,
		fields=["name", "account_type", "company"],
		order_by="name asc",
		limit=cint(limit) or 100,
	)


@frappe.whitelist()
def save_settings(settings):
	"""Update Pharmacy Settings (requires Pharmacy Owner or System Manager)."""
	roles = frappe.get_roles()
	if not any(r in roles for r in ("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner or System Manager can change settings"), frappe.PermissionError)

	data = frappe.parse_json(settings) if isinstance(settings, str) else settings
	s = frappe.get_single("Pharmacy Settings")

	allowed = {
		"pharmacy_name", "tagline", "pharmacy_logo",
		"enable_pick_desk", "enable_review_desk", "allow_review_qty_update", "enable_handover_desk",
		"payment_collection_desk", "default_warehouse", "default_price_list", "default_pos_profile",
		"default_customer", "currency_symbol", "items_per_page", "pos_session_timeout",
		"show_stock_level",
		"selling_price_source", "buying_price_source",
		"enable_tax", "tax_rate", "tax_account",
		"low_stock_threshold", "expiry_alert_days",
		"enable_receipt_printing", "receipt_header", "receipt_footer", "receipt_width_mm",
		"batch_selection_mode", "date_format",
		"enable_ocr", "ocr_language", "ocr_preprocess", "ocr_default_doctype", "ocr_min_confidence",
		"ocr_column_keywords",
		"ocr_engine", "ocr_cloud_region",
		"ai_backend", "ai_model", "ai_endpoint", "ai_trigger",
		"enable_pos_ocr", "pos_ocr_engine_mode",
		# Cash management (Phase 2)
		"cash_safe_account", "max_cash_variance",
		"cash_drop_approval_threshold", "cash_pickup_approval_threshold",
	}
	# Password fields: only overwrite when the client sent a non-empty value, so
	# saving other settings doesn't accidentally wipe a previously-stored key.
	password_fields = {"ocr_cloud_api_key", "ai_api_key"}
	for key, val in data.items():
		if key in allowed:
			setattr(s, key, val)
		elif key in password_fields and val:
			setattr(s, key, val)

	# Child table: pickup_destinations — replace in one shot if provided
	if "pickup_destinations" in data and isinstance(data["pickup_destinations"], list):
		s.set("pickup_destinations", [])
		for row in data["pickup_destinations"]:
			label = (row.get("label") or "").strip()
			account = (row.get("account") or "").strip()
			if label and account:
				s.append("pickup_destinations", {"label": label, "account": account})

	s.flags.ignore_permissions = True
	s.save()
	frappe.db.commit()
	return {"status": "ok"}


@frappe.whitelist()
def get_users(search="", page=1, page_size=20):
	"""List users who have at least one pharmacy role."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	pharmacy_roles = (
		"Pharmacy Owner", "Pharmacy Manager", "Store Manager", "Pharmacist",
		"Cashier", "Picker", "Reviewer", "Handover Employee",
		"Purchase Manager", "Inventory Manager", "Accountant", "Auditor",
	)

	search_cond = ""
	vals = {"roles": pharmacy_roles, "lim": page_size, "off": offset}
	if search:
		search_cond = "AND (u.full_name LIKE %(sq)s OR u.name LIKE %(sq)s)"
		vals["sq"] = f"%{search}%"

	rows = frappe.db.sql(
		f"""
		SELECT DISTINCT u.name AS user_id, u.full_name, u.user_image,
		       u.enabled, u.last_login,
		       GROUP_CONCAT(hr.role SEPARATOR ', ') AS roles
		FROM `tabUser` u
		INNER JOIN `tabHas Role` hr ON hr.parent = u.name
		WHERE hr.role IN %(roles)s AND u.name NOT IN ('Administrator','Guest')
		  {search_cond}
		GROUP BY u.name
		ORDER BY u.full_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		vals,
		as_dict=True,
	)

	total = frappe.db.sql(
		f"""SELECT COUNT(DISTINCT u.name) FROM `tabUser` u
		    INNER JOIN `tabHas Role` hr ON hr.parent = u.name
		    WHERE hr.role IN %(roles)s AND u.name NOT IN ('Administrator','Guest') {search_cond}""",
		vals,
	)[0][0]

	return {"users": rows, "total": int(total)}


@frappe.whitelist()
def get_user_roles(user):
	"""Return current pharmacy roles for a user."""
	pharmacy_roles = [
		"Pharmacy Owner", "Pharmacy Manager", "Store Manager", "Pharmacist",
		"Cashier", "Picker", "Reviewer", "Handover Employee",
		"Purchase Manager", "Inventory Manager", "Accountant", "Auditor",
	]
	assigned = frappe.get_roles(user)
	return {r: (r in assigned) for r in pharmacy_roles}


@frappe.whitelist()
def update_user_roles(user, roles):
	"""Add/remove pharmacy roles for a user (safe — only touches pharmacy roles)."""
	caller_roles = frappe.get_roles()
	if not any(r in caller_roles for r in ("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner can manage user roles"), frappe.PermissionError)

	roles = frappe.parse_json(roles) if isinstance(roles, str) else roles
	pharmacy_roles = {
		"Pharmacy Owner", "Pharmacy Manager", "Store Manager", "Pharmacist",
		"Cashier", "Picker", "Reviewer", "Handover Employee",
		"Purchase Manager", "Inventory Manager", "Accountant", "Auditor",
	}

	user_doc = frappe.get_doc("User", user)
	# Remove existing pharmacy roles
	user_doc.roles = [r for r in user_doc.roles if r.role not in pharmacy_roles]
	# Add selected roles
	for role, enabled in roles.items():
		if enabled and role in pharmacy_roles:
			user_doc.append("roles", {"role": role})

	user_doc.flags.ignore_permissions = True
	user_doc.save()
	return {"status": "ok"}


@frappe.whitelist()
def create_user(email, full_name, roles, mobile_no="", send_welcome=0):
	"""Create a new Frappe user with the given pharmacy roles."""
	caller_roles = frappe.get_roles()
	if not any(r in caller_roles for r in ("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner can create users"), frappe.PermissionError)

	email = (email or "").strip().lower()
	if not email:
		frappe.throw(_("Email is required"))
	if frappe.db.exists("User", email):
		frappe.throw(_(f"User {email} already exists"))

	roles = frappe.parse_json(roles) if isinstance(roles, str) else roles
	pharmacy_roles = {
		"Pharmacy Owner", "Pharmacy Manager", "Store Manager", "Pharmacist",
		"Cashier", "Picker", "Reviewer", "Handover Employee",
		"Purchase Manager", "Inventory Manager", "Accountant", "Auditor",
	}

	full_name = (full_name or "").strip() or email
	name_parts = full_name.split(None, 1)

	doc = frappe.new_doc("User")
	doc.email = email
	doc.first_name = name_parts[0]
	doc.last_name = name_parts[1] if len(name_parts) > 1 else ""
	doc.full_name = full_name
	doc.mobile_no = (mobile_no or "").strip()
	doc.send_welcome_email = cint(send_welcome)
	doc.language = "en"

	for role, enabled in (roles.items() if isinstance(roles, dict) else {r: True for r in roles}.items()):
		if enabled and role in pharmacy_roles:
			doc.append("roles", {"role": role})

	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()
	return {"user_id": doc.name, "full_name": doc.full_name}


@frappe.whitelist()
def toggle_user_enabled(user):
	"""Enable or disable a user. Only Pharmacy Owner / System Manager may call this."""
	caller_roles = frappe.get_roles()
	if not any(r in caller_roles for r in ("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner can enable/disable users"), frappe.PermissionError)
	if user in ("Administrator", "Guest"):
		frappe.throw(_("Cannot change system users"))

	doc = frappe.get_doc("User", user)
	doc.enabled = 0 if doc.enabled else 1
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"user": user, "enabled": doc.enabled}


@frappe.whitelist()
def get_import_template():
	"""Return CSV template content for medicine import."""
	headers = [
		"item_code", "item_name", "generic_name", "salt_composition",
		"strength", "dosage_form", "manufacturer", "drug_registration_no",
		"atc_code", "storage_condition", "pack_size",
		"standard_rate", "is_otc", "requires_prescription", "controlled_substance",
	]
	example = [
		"PARA-500", "Panadol 500mg", "Paracetamol", "Paracetamol 500mg",
		"500mg", "Tablet", "GlaxoSmithKline", "REG-12345",
		"N02BE01", "Room Temperature", "10 tablets/strip",
		"25.00", "1", "0", "0",
	]
	return {
		"headers": headers,
		"example": example,
		"csv_content": ",".join(headers) + "\n" + ",".join(example),
	}


@frappe.whitelist()
def import_medicines_csv(csv_content):
	"""Import medicines from CSV content. Returns summary."""
	csv_content = csv_content or ""
	reader = csv.DictReader(io.StringIO(csv_content))

	required_cols = {"item_code", "item_name"}
	optional_text = {
		"generic_name", "salt_composition", "strength", "dosage_form",
		"manufacturer", "drug_registration_no", "atc_code",
		"storage_condition", "pack_size",
	}
	optional_check = {"is_otc", "requires_prescription", "controlled_substance"}

	created = updated = errors = 0
	error_rows = []

	for i, row in enumerate(reader, start=2):
		if not row.get("item_code") or not row.get("item_name"):
			errors += 1
			error_rows.append({"row": i, "error": "item_code and item_name are required"})
			continue
		try:
			if frappe.db.exists("Item", row["item_code"]):
				doc = frappe.get_doc("Item", row["item_code"])
				existed = True
			else:
				doc = frappe.new_doc("Item")
				doc.item_code = row["item_code"]
				doc.item_group = "Products"
				doc.stock_uom = "Nos"
				doc.is_stock_item = 1
				existed = False

			doc.item_name = row["item_name"]
			doc.is_medicine = 1
			doc.standard_rate = flt(row.get("standard_rate", 0))

			for col in optional_text:
				if row.get(col):
					setattr(doc, col, row[col])
			for col in optional_check:
				if row.get(col) is not None:
					setattr(doc, col, cint(row[col]))

			doc.flags.ignore_permissions = True
			doc.flags.ignore_mandatory = True
			if existed:
				doc.save()
				updated += 1
			else:
				doc.insert()
				created += 1
		except Exception as e:
			errors += 1
			error_rows.append({"row": i, "item_code": row.get("item_code", ""), "error": str(e)})

	frappe.db.commit()
	return {
		"created": created,
		"updated": updated,
		"errors": errors,
		"error_rows": error_rows[:20],
	}
