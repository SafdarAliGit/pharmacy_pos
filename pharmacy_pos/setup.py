import frappe


def after_install():
	_ensure_pharmacy_settings()
	_ensure_payment_modes()
	_set_mode_of_payment_accounts()
	_allow_fractional_uoms()
	_try_install_ocr_deps()
	_ensure_supplier_ocr_field()
	_ensure_supervisor_pin_fields()
	_ensure_pos_profile_denom_field()
	_seed_expense_categories()


def after_migrate():
	_ensure_pharmacy_settings()
	_create_medicine_search_index()
	_ensure_payment_modes()
	_set_mode_of_payment_accounts()
	_allow_fractional_uoms()
	_ensure_supplier_ocr_field()
	_ensure_supervisor_pin_fields()
	_ensure_pos_profile_denom_field()
	_seed_expense_categories()


def _seed_expense_categories():
	"""Seed a starter set of expense category labels so a new install has a
	usable dropdown out of the box. Accounts are left blank — the admin is
	expected to map each label to the correct Expense Account (or create one
	inline on the /pharmacy/expenses settings surface). Idempotent: skips when
	the table already has rows."""
	try:
		s = frappe.get_single("Pharmacy Settings")
		if s.get("expense_categories"):
			return
		starter_labels = [
			"Electricity",
			"Rent",
			"Salaries",
			"Supplies",
			"Repairs & Maintenance",
			"Marketing",
			"Transport",
			"Bank Charges",
			"Office Supplies",
			"Other",
		]
		for label in starter_labels:
			s.append("expense_categories", {"label": label, "account": ""})
		s.flags.ignore_permissions = True
		s.save()
		frappe.db.commit()
	except Exception:
		pass


def _ensure_supervisor_pin_fields():
	"""Add PIN + lockout tracking fields on User.

	The PIN is stored as a Password fieldtype — Frappe bcrypts it on save and
	never returns it over any API. Lockout bookkeeping is kept alongside so a
	compromised terminal can't brute-force a manager PIN.
	"""
	try:
		from frappe.custom.doctype.custom_field.custom_field import create_custom_field
		create_custom_field("User", {
			"fieldname":   "pharmacy_supervisor_pin",
			"label":       "Pharmacy Supervisor PIN",
			"fieldtype":   "Password",
			"insert_after": "mute_sounds",
			"description": "4–6 digit PIN used to approve variance overrides, no-sales, and above-threshold cash ops at the POS terminal. Hashed at rest.",
			"read_only":   0,
			"hidden":      0,
		})
		create_custom_field("User", {
			"fieldname":    "pharmacy_pin_locked_until",
			"label":        "Supervisor PIN Locked Until",
			"fieldtype":    "Datetime",
			"insert_after": "pharmacy_supervisor_pin",
			"description":  "Set by the PIN verifier after too many failed attempts.",
			"read_only":    1,
			"hidden":       1,
		})
		create_custom_field("User", {
			"fieldname":    "pharmacy_pin_fail_count",
			"label":        "Supervisor PIN Fail Count",
			"fieldtype":    "Int",
			"insert_after": "pharmacy_pin_locked_until",
			"read_only":    1,
			"hidden":       1,
		})
		create_custom_field("User", {
			"fieldname":    "pharmacy_pin_first_fail_time",
			"label":        "Supervisor PIN First Fail At",
			"fieldtype":    "Datetime",
			"insert_after": "pharmacy_pin_fail_count",
			"read_only":    1,
			"hidden":       1,
		})
	except Exception:
		pass


def _ensure_pos_profile_denom_field():
	"""Toggle on POS Profile that decides whether the close screen shows a
	cash denomination grid (default ON) or a single counted-amount input."""
	try:
		from frappe.custom.doctype.custom_field.custom_field import create_custom_field
		create_custom_field("POS Profile", {
			"fieldname":    "enable_denomination_count",
			"label":        "Enable Cash Denomination Count at Close",
			"fieldtype":    "Check",
			"default":      "1",
			"insert_after": "write_off_limit",
			"description":  "When ON, the close-shift screen shows a per-denomination count grid for cash. OFF = single amount input.",
		})
	except Exception:
		pass


def _ensure_supplier_ocr_field():
	"""Add a Long Text field on Supplier for per-supplier OCR column overrides.
	Written to each time a user teaches a mapping via drag-drop; read on every
	scan so repeat scans from the same supplier auto-apply their mapping."""
	try:
		from frappe.custom.doctype.custom_field.custom_field import create_custom_field
		create_custom_field("Supplier", {
			"fieldname":   "ocr_column_overrides",
			"label":       "OCR Column Overrides",
			"fieldtype":   "Small Text",
			"insert_after": "supplier_details",
			"description": "Per-supplier column-header → canonical-field rules learned from OCR scans. One rule per line: <code>synonym = field</code>. Auto-populated by Pharmacy POS OCR wizard.",
			"read_only":   0,
			"hidden":      0,
		})
	except Exception:
		pass


def _try_install_ocr_deps():
	"""Best-effort install of OCR runtime deps. Never blocks setup."""
	try:
		from pharmacy_pos.pharmacy_pos.api.ocr_purchase import try_install_on_setup
		try_install_on_setup()
	except Exception:
		pass


def _create_medicine_search_index():
	"""Delegate FULLTEXT index creation to the medicine API module."""
	try:
		from pharmacy_pos.pharmacy_pos.api.medicine import create_medicine_search_index
		create_medicine_search_index()
	except Exception:
		pass


def _ensure_payment_modes():
	"""Create Pakistan-specific payment modes if they don't exist."""
	try:
		modes = [
			{"mode_of_payment": "Cash",      "type": "Cash"},
			{"mode_of_payment": "JazzCash",  "type": "General"},
			{"mode_of_payment": "Easypaisa", "type": "General"},
			{"mode_of_payment": "Raast",     "type": "General"},
			{"mode_of_payment": "Card",      "type": "General"},
			{"mode_of_payment": "Credit",    "type": "General"},
		]
		for m in modes:
			if not frappe.db.exists("Mode of Payment", m["mode_of_payment"]):
				doc = frappe.new_doc("Mode of Payment")
				doc.mode_of_payment = m["mode_of_payment"]
				doc.type = m["type"]
				doc.insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		pass


# ---------------------------------------------------------------------------
# Payment account setup
# ---------------------------------------------------------------------------

def _auto_detect_accounts(cname):
	"""
	Return (cash_account, bank_account) for *cname* by querying the chart
	of accounts.  Either value may be None if not found.
	"""
	cash = frappe.db.get_value(
		"Account",
		{"account_type": "Cash", "company": cname, "is_group": 0, "disabled": 0},
		"name",
		order_by="creation asc",
	)
	bank = frappe.db.get_value(
		"Account",
		{"account_type": "Bank", "company": cname, "is_group": 0, "disabled": 0},
		"name",
		order_by="creation asc",
	) or cash
	return cash, bank


def _set_mode_of_payment_accounts():
	"""
	Push account mappings from Pharmacy Settings → Mode of Payment records.

	Priority:
	  1. Explicit rows in Pharmacy Settings → payment_mode_accounts child table
	  2. Auto-detected Cash / Bank account for the company (fallback)

	Only adds an account row if that company is not already configured on the
	Mode of Payment — existing rows are never overwritten.
	"""
	try:
		payment_modes = ["Cash", "JazzCash", "Easypaisa", "Raast", "Card", "Credit"]
		companies = frappe.get_all("Company", fields=["name", "abbr"])

		# Build configured mapping {mop_name: account_name} from Pharmacy Settings
		try:
			s = frappe.get_single("Pharmacy Settings")
			configured = {
				r.mode_of_payment: r.account
				for r in s.get("payment_mode_accounts", [])
				if r.mode_of_payment and r.account
			}
		except Exception:
			configured = {}

		for company in companies:
			cname = company.name

			# Auto-detect accounts for this company (used as fallback)
			cash_account, bank_account = _auto_detect_accounts(cname)

			for mop_name in payment_modes:
				if not frappe.db.exists("Mode of Payment", mop_name):
					continue

				mop_doc = frappe.get_doc("Mode of Payment", mop_name)

				# Skip if this company is already configured
				if any(a.company == cname for a in mop_doc.get("accounts", [])):
					continue

				# 1. Prefer explicit setting
				account = configured.get(mop_name)

				# 2. Fall back to auto-detected account based on MoP type
				if not account:
					account = cash_account if mop_doc.type == "Cash" else bank_account

				if not account:
					continue

				mop_doc.append("accounts", {
					"company":         cname,
					"default_account": account,
				})
				mop_doc.save(ignore_permissions=True)

		frappe.db.commit()
	except Exception:
		pass


def _ensure_pharmacy_settings():
	"""
	Create the Pharmacy Settings singleton if it doesn't exist yet.
	Also pre-seeds the payment_mode_accounts child table with auto-detected
	accounts so the admin has a sensible starting point.
	"""
	try:
		if not frappe.db.exists("Pharmacy Settings", "Pharmacy Settings"):
			doc = frappe.new_doc("Pharmacy Settings")
			doc.pharmacy_name        = "Pharmacy POS"
			doc.currency_symbol      = "₨"
			doc.enable_pick_desk     = 1
			doc.enable_review_desk   = 1
			doc.enable_handover_desk = 1
			doc.payment_collection_desk = "POS"
			doc.items_per_page       = 20
			doc.pos_session_timeout  = 480
			doc.insert(ignore_permissions=True)
			frappe.db.commit()

		# Seed payment_mode_accounts if the table is empty
		s = frappe.get_single("Pharmacy Settings")
		if not s.get("payment_mode_accounts"):
			_seed_payment_mode_accounts(s)

	except Exception:
		pass


def _seed_payment_mode_accounts(settings_doc):
	"""
	Auto-detect Cash/Bank accounts for the first company found and pre-populate
	the payment_mode_accounts child table.  This gives the admin a starting
	point; they can edit and save the Settings page to adjust.
	"""
	try:
		company_row = frappe.db.get_value("Company", {}, ["name", "abbr"], as_dict=True, order_by="creation asc")
		if not company_row:
			return

		cash_account, bank_account = _auto_detect_accounts(company_row.name)
		if not cash_account:
			return

		payment_modes = [
			{"mode_of_payment": "Cash",      "type": "Cash"},
			{"mode_of_payment": "JazzCash",  "type": "General"},
			{"mode_of_payment": "Easypaisa", "type": "General"},
			{"mode_of_payment": "Raast",     "type": "General"},
			{"mode_of_payment": "Card",      "type": "General"},
			{"mode_of_payment": "Credit",    "type": "General"},
		]
		for m in payment_modes:
			account = cash_account if m["type"] == "Cash" else bank_account
			settings_doc.append("payment_mode_accounts", {
				"mode_of_payment": m["mode_of_payment"],
				"account":         account,
			})

		settings_doc.flags.ignore_permissions = True
		settings_doc.save()
		frappe.db.commit()
	except Exception:
		pass


def _allow_fractional_uoms():
	"""Pharmacy sells fractional quantities (e.g. 2.5 tablets). Without this,
	ERPNext's Sales Invoice validation rejects the consolidated invoice created
	on POS Closing Entry submit, leaving the closing in a Failed state."""
	pharmacy_uoms = ["Nos", "Strip", "Tablet", "Capsule", "Unit"]
	try:
		for uom in pharmacy_uoms:
			if frappe.db.exists("UOM", uom):
				frappe.db.set_value("UOM", uom, "must_be_whole_number", 0)
		frappe.db.commit()
	except Exception:
		pass
