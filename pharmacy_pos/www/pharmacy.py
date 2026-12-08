import json

import frappe


def get_context(context):
	# Block unauthenticated access — redirect to Frappe login with return URL
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/pharmacy-login?redirect-to=/pharmacy"
		raise frappe.Redirect

	context.no_cache = 1
	context.show_sidebar = False

	# Inject boot data for the portal JS shell
	user_roles = frappe.get_roles()
	user_info = frappe.db.get_value(
		"User",
		frappe.session.user,
		["full_name", "user_image"],
		as_dict=True,
	) or {}

	settings = _get_settings()

	context.ph_boot = json.dumps(
		{
			"user": frappe.session.user,
			"full_name": user_info.get("full_name") or frappe.session.user,
			"user_image": user_info.get("user_image") or "",
			"roles": user_roles,
			"csrf_token": frappe.sessions.get_csrf_token(),
			"settings": settings,
			"site_url": frappe.utils.get_url(),
		},
		default=str,
	)


def _get_settings():
	try:
		from frappe.utils import cint, flt
		s = frappe.get_single("Pharmacy Settings")
		return {
			"pharmacy_name":          s.pharmacy_name or "Pharmacy POS",
			"pharmacy_logo":          s.pharmacy_logo or "",
			"tagline":                s.tagline or "",
			"enable_pick_desk":       bool(s.enable_pick_desk),
			"enable_review_desk":     bool(s.enable_review_desk),
			"enable_handover_desk":   bool(s.enable_handover_desk),
			"payment_collection_desk": s.payment_collection_desk or "POS",
			"currency_symbol":        s.currency_symbol or "₨",
			"show_stock_level":       bool(s.show_stock_level if hasattr(s, "show_stock_level") else True),
			"items_per_page":         cint(s.items_per_page) or 20,
			"default_warehouse":      s.default_warehouse or "",
			"default_price_list":     s.default_price_list or "",
			"default_pos_profile":    getattr(s, "default_pos_profile", "") or "",
			"default_customer":       s.default_customer or "",
			"pos_session_timeout":    cint(s.pos_session_timeout) or 480,
			"selling_price_source":   getattr(s, "selling_price_source", "") or "Price List",
			"buying_price_source":    getattr(s, "buying_price_source", "") or "Price List",
			"enable_tax":             bool(getattr(s, "enable_tax", False)),
			"tax_rate":               flt(getattr(s, "tax_rate", 0)),
			"low_stock_threshold":    cint(getattr(s, "low_stock_threshold", 10)) or 10,
			"enable_receipt_printing": bool(getattr(s, "enable_receipt_printing", False)),
			"enable_ocr":             bool(getattr(s, "enable_ocr", False)),
			"enable_pos_ocr":         bool(getattr(s, "enable_pos_ocr", False)),
			"pos_ocr_engine_mode":    getattr(s, "pos_ocr_engine_mode", "Auto") or "Auto",
		}
	except Exception:
		return {
			"pharmacy_name":          "Pharmacy POS",
			"pharmacy_logo":          "",
			"tagline":                "",
			"enable_pick_desk":       True,
			"enable_review_desk":     True,
			"enable_handover_desk":   True,
			"payment_collection_desk": "POS",
			"currency_symbol":        "₨",
			"show_stock_level":       True,
			"items_per_page":         20,
			"default_warehouse":      "",
			"default_price_list":     "",
			"default_pos_profile":    "",
			"default_customer":       "",
			"pos_session_timeout":    480,
			"selling_price_source":   "Price List",
			"buying_price_source":    "Price List",
			"enable_tax":             False,
			"tax_rate":               0,
			"low_stock_threshold":    10,
			"enable_receipt_printing": False,
			"enable_ocr":             False,
			"enable_pos_ocr":         False,
			"pos_ocr_engine_mode":    "Auto",
		}
