import frappe
from frappe.utils import cint, flt

# Pages and the roles permitted to access them.
# "*" means any authenticated user.
PAGE_PERMISSIONS = {
	"dashboard": ["*"],
	"pos": ["Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"sales": ["Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"returns": ["Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"pick": ["Picker", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"review": ["Pharmacist", "Reviewer", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"handover": [
		"Handover Employee",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"medicines": ["*"],
	"barcodes": [
		"Inventory Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"categories": ["Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"stock": [
		"Inventory Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"batches": [
		"Inventory Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"warehouses": [
		"Inventory Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"transfers": [
		"Inventory Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"suppliers": [
		"Purchase Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"purchase-orders": [
		"Purchase Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"purchase-receipts": [
		"Purchase Manager",
		"Store Manager",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"customers": [
		"Cashier",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"credit": [
		"Cashier",
		"Accountant",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"cash": [
		"Cashier",
		"Accountant",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"shifts": [
		"Cashier",
		"Accountant",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"receive-payment": [
		"Cashier",
		"Pharmacist",
		"Pharmacy Manager",
		"Pharmacy Owner",
		"System Manager",
	],
	"reports": [
		"Pharmacy Manager",
		"Pharmacy Owner",
		"Accountant",
		"Auditor",
		"System Manager",
	],
	"reports/expiry": ["Pharmacy Manager", "Pharmacy Owner", "Accountant", "Auditor", "System Manager"],
	"reports/purchase": ["Pharmacy Manager", "Pharmacy Owner", "Accountant", "Auditor", "System Manager"],
	"reports/low-stock": ["Inventory Manager", "Store Manager", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"reports/batch":     ["Inventory Manager", "Store Manager", "Pharmacy Manager", "Pharmacy Owner", "Accountant", "Auditor", "System Manager"],
	"imports": ["Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"users": ["Pharmacy Owner", "System Manager"],
	"settings": ["Pharmacy Owner", "System Manager"],
	"profile": ["*"],
}


def has_page_access(page: str) -> bool:
	if frappe.session.user == "Guest":
		return False
	allowed = PAGE_PERMISSIONS.get(page, [])
	if "*" in allowed:
		return True
	return bool(set(allowed) & set(frappe.get_roles()))


def has_app_permission() -> bool:
	return frappe.session.user != "Guest"


@frappe.whitelist()
def get_portal_context():
	"""Return everything the portal JS shell needs at boot time."""
	if frappe.session.user == "Guest":
		frappe.throw("Authentication required", frappe.AuthenticationError)

	user_roles = frappe.get_roles()
	access = {}
	for page, allowed in PAGE_PERMISSIONS.items():
		access[page] = "*" in allowed or bool(set(allowed) & set(user_roles))

	settings = _get_pharmacy_settings()

	return {
		"user": frappe.session.user,
		"full_name": frappe.session.data.get("full_name") or frappe.session.user,
		"roles": user_roles,
		"access": access,
		"settings": settings,
	}


def _get_pharmacy_settings() -> dict:
	try:
		s = frappe.get_single("Pharmacy Settings")
		return {
			"pharmacy_name": s.pharmacy_name or "Pharmacy POS",
			"pharmacy_logo": s.pharmacy_logo or "",
			"enable_pick_desk": bool(s.enable_pick_desk),
			"enable_review_desk": bool(s.enable_review_desk),
			"enable_handover_desk": bool(s.enable_handover_desk),
			"payment_collection_desk": s.payment_collection_desk or "POS",
			"currency_symbol": s.currency_symbol or "₨",
			"date_format": getattr(s, 'date_format', 'DD-MM-YYYY') or 'DD-MM-YYYY',
			"default_warehouse": s.default_warehouse or "",
			"default_price_list": s.default_price_list or "",
			"low_stock_threshold": cint(getattr(s, 'low_stock_threshold', 10)) or 10,
			"expiry_alert_days": cint(getattr(s, 'expiry_alert_days', 30)) or 30,
			"enable_receipt_printing": bool(getattr(s, 'enable_receipt_printing', False)),
			"enable_tax": bool(getattr(s, 'enable_tax', False)),
			"tax_rate": flt(getattr(s, 'tax_rate', 0)),
			"batch_selection_mode": getattr(s, 'batch_selection_mode', 'Manual') or 'Manual',
			"show_stock_level": bool(getattr(s, 'show_stock_level', True)),
			"enable_pos_ocr": bool(getattr(s, 'enable_pos_ocr', False)),
			"pos_ocr_engine_mode": getattr(s, 'pos_ocr_engine_mode', 'Auto') or 'Auto',
		}
	except Exception:
		return {
			"pharmacy_name": "Pharmacy POS",
			"pharmacy_logo": "",
			"enable_pick_desk": True,
			"enable_review_desk": True,
			"enable_handover_desk": True,
			"payment_collection_desk": "POS",
			"currency_symbol": "₨",
			"date_format": "DD-MM-YYYY",
			"default_warehouse": "",
			"default_price_list": "",
			"low_stock_threshold": 10,
			"expiry_alert_days": 30,
			"enable_receipt_printing": False,
			"enable_tax": False,
			"tax_rate": 0.0,
			"batch_selection_mode": "Manual",
			"show_stock_level": True,
			"enable_pos_ocr": False,
			"pos_ocr_engine_mode": "Auto",
		}
