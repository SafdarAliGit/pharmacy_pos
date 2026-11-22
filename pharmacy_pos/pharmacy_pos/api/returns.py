import frappe
from frappe import _
from frappe.utils import cint, flt, today, now_datetime, add_days, nowtime


@frappe.whitelist()
def get_returnable_orders(search="", date_from=None, date_to=None, page=1, page_size=20):
	"""Completed orders eligible for return (within 30 days)."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	conds = [
		"o.workflow_state = 'Complete'",
		"o.docstatus < 2",
		"o.posting_date BETWEEN %(d1)s AND %(d2)s",
		"(o.is_return IS NULL OR o.is_return = 0)",
	]
	vals = {"d1": date_from, "d2": date_to}

	if search:
		conds.append("(o.name LIKE %(sq)s OR o.customer_name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Order` o WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT o.name, o.posting_date, o.posting_time,
		       o.customer_name, o.grand_total, o.payment_method,
		       o.cashier, o.pos_invoice,
		       (SELECT COUNT(*) FROM `tabPharmacy Order Item` WHERE parent = o.name) AS item_count,
		       ABS(COALESCE((SELECT SUM(grand_total) FROM `tabPharmacy Order`
		        WHERE return_against = o.name AND workflow_state = 'Complete'), 0)) AS returned_amount
		FROM `tabPharmacy Order` o
		WHERE {where}
		ORDER BY o.posting_date DESC, o.posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"orders": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_order_items_for_return(order_name):
	"""Items in an order available to return (excluding already-returned qty)."""
	items = frappe.db.sql(
		"""
		SELECT oi.item_code, oi.item_name, oi.generic_name,
		       oi.dosage_form, oi.qty, oi.rate, oi.amount,
		       oi.batch_no, oi.warehouse,
		       ABS(COALESCE((
		         SELECT SUM(ri.qty)
		         FROM `tabPharmacy Order Item` ri
		         INNER JOIN `tabPharmacy Order` ro ON ro.name = ri.parent
		         WHERE ri.item_code = oi.item_code
		           AND ro.return_against = oi.parent
		           AND ro.workflow_state = 'Complete'
		       ), 0)) AS already_returned_qty
		FROM `tabPharmacy Order Item` oi
		WHERE oi.parent = %(name)s
		""",
		{"name": order_name},
		as_dict=True,
	)
	for item in items:
		item["returnable_qty"] = flt(item["qty"]) - flt(item["already_returned_qty"])
	return [i for i in items if i["returnable_qty"] > 0]


@frappe.whitelist()
def create_return(order_name, items, reason=""):
	"""
	Create a return against a completed Pharmacy Order.

	Mirrors ERPNext POS return behaviour:
	  1. Pharmacy Order return (is_return=1, negative qty/amount) for internal tracking.
	  2. POS Invoice return (is_return=1, submitted) so the refund flows through the
	     POS session reconciliation and closing entry exactly as it does in native ERPNext POS.
	"""
	items = frappe.parse_json(items) if isinstance(items, str) else items
	if not items:
		frappe.throw(_("No items selected for return"))

	original = frappe.get_doc("Pharmacy Order", order_name)
	if original.workflow_state != "Complete":
		frappe.throw(_("Can only return completed orders"))

	# Validate quantities against remaining returnable qty (original minus already returned)
	already_returned = {
		row["item_code"]: flt(row["returned_qty"])
		for row in frappe.db.sql("""
			SELECT ri.item_code, ABS(SUM(ri.qty)) AS returned_qty
			FROM `tabPharmacy Order Item` ri
			INNER JOIN `tabPharmacy Order` ro ON ro.name = ri.parent
			WHERE ro.return_against = %(order)s AND ro.workflow_state = 'Complete'
			GROUP BY ri.item_code
		""", {"order": order_name}, as_dict=True)
	}
	returnable_qty_map = {
		i.item_code: flt(i.qty) - already_returned.get(i.item_code, 0)
		for i in original.order_items
	}
	for item in items:
		code = item.get("item_code")
		qty  = flt(item.get("qty", 0))
		if qty <= 0:
			frappe.throw(_(f"Return quantity for {code} must be positive"))
		if qty > returnable_qty_map.get(code, 0):
			frappe.throw(_(f"Return qty for {code} exceeds returnable qty"))

	# ── 1. Pharmacy Order return ─────────────────────────────────────────────
	ret = frappe.new_doc("Pharmacy Order")
	ret.return_against  = order_name
	ret.is_return       = 1
	ret.customer        = original.customer or ""
	ret.customer_name   = original.customer_name or ""
	ret.posting_date    = today()
	ret.posting_time    = str(now_datetime().time())
	ret.cashier         = frappe.session.user
	ret.payment_method  = original.payment_method
	ret.notes           = reason or f"Return against {order_name}"
	ret.workflow_state  = "Complete"

	for item in items:
		orig_item = next(
			(i for i in original.order_items if i.item_code == item["item_code"]), None
		)
		if orig_item:
			ret.append("order_items", {
				"item_code":    item["item_code"],
				"item_name":    orig_item.item_name,
				"generic_name": orig_item.generic_name or "",
				"dosage_form":  orig_item.dosage_form  or "",
				"qty":          -flt(item["qty"]),
				"rate":          flt(orig_item.rate),
				"amount":       -flt(item["qty"]) * flt(orig_item.rate),
				"batch_no":      orig_item.batch_no or "",
				"warehouse":     orig_item.warehouse or "",
				"uom":           orig_item.uom or "Nos",
			})

	ret.flags.ignore_permissions = True
	ret.flags.ignore_mandatory   = True
	ret.insert()

	# ── 2. POS Invoice return ────────────────────────────────────────────────
	pos_invoice_return = None
	if original.pos_invoice and frappe.db.exists("POS Invoice", original.pos_invoice):
		pos_invoice_return = _create_pos_invoice_return(ret, original)
		if pos_invoice_return:
			frappe.db.set_value("Pharmacy Order", ret.name, "pos_invoice", pos_invoice_return)

	frappe.db.commit()
	return {
		"name":        ret.name,
		"grand_total": ret.grand_total,
		"pos_invoice": pos_invoice_return or "",
	}


def _create_pos_invoice_return(return_order, original_order):
	"""
	Create and submit a POS Invoice with is_return=1 against the original POS Invoice.

	Negative item quantities → stock returned to warehouse.
	Negative payment amount  → refund recorded in the payment method ledger.
	The invoice is included in the session's payment_totals (which SUM(amount)),
	so the POS Closing Entry reconciliation automatically nets out the refund.
	"""
	try:
		if not frappe.db.exists("DocType", "POS Invoice"):
			return None

		original_inv_name = original_order.pos_invoice
		if not original_inv_name or not frappe.db.exists("POS Invoice", original_inv_name):
			return None

		original_inv = frappe.get_doc("POS Invoice", original_inv_name)

		# Map return quantities by item_code (qty values are already negative)
		return_map = {i.item_code: i for i in return_order.order_items}

		invoice = frappe.new_doc("POS Invoice")
		invoice.is_return           = 1
		invoice.return_against      = original_inv_name
		invoice.customer            = original_inv.customer
		invoice.company             = original_inv.company
		invoice.posting_date        = return_order.posting_date
		invoice.posting_time        = str(return_order.posting_time or nowtime())
		invoice.set_posting_time    = 1
		invoice.is_pos              = 1
		invoice.pos_profile         = original_inv.pos_profile
		invoice.debit_to            = original_inv.debit_to
		invoice.selling_price_list  = original_inv.selling_price_list
		invoice.price_list_currency = (
			original_inv.price_list_currency
			or frappe.db.get_value("Company", original_inv.company, "default_currency")
			or "PKR"
		)
		invoice.plc_conversion_rate = 1.0
		invoice.remarks = (
			f"Return: {return_order.name} | Original: {original_inv_name}"
			f" | Order: {original_order.name}"
		)

		subtotal = flt(0)
		for orig_item in original_inv.items:
			if orig_item.item_code not in return_map:
				continue
			ret_item = return_map[orig_item.item_code]
			qty      = flt(ret_item.qty)       # negative
			rate     = flt(orig_item.rate)
			amount   = qty * rate              # negative
			batch_no = orig_item.batch_no or None
			subtotal += amount
			item_row = {
				"item_code":         orig_item.item_code,
				"item_name":         orig_item.item_name,
				"description":       orig_item.description or orig_item.item_name,
				"qty":               qty,
				"stock_qty":         qty,   # negative; needed by make_bundle_using_old_serial_batch_fields
				"rate":              rate,
				"price_list_rate":   rate,
				"amount":            amount,
				"base_rate":         rate,
				"base_amount":       amount,
				"net_rate":          rate,
				"net_amount":        amount,
				"conversion_factor": 1.0,
				"uom":               orig_item.uom      or "Nos",
				"stock_uom":         orig_item.stock_uom or orig_item.uom or "Nos",
				"warehouse":         orig_item.warehouse,
				"income_account":    orig_item.income_account,
				"batch_no":          batch_no,
			}
			if batch_no:
				# on_submit creates a SerialBatchBundle for this return item (same flag as sales)
				item_row["use_serial_batch_fields"] = 1
			invoice.append("items", item_row)

		if not invoice.items:
			return None

		grand_total = subtotal  # negative

		# Set all total fields explicitly — same pattern as _create_pos_invoice
		invoice.total              = subtotal
		invoice.net_total          = subtotal
		invoice.base_total         = subtotal
		invoice.base_net_total     = subtotal
		invoice.grand_total        = grand_total
		invoice.base_grand_total   = grand_total
		invoice.rounded_total      = grand_total
		invoice.base_rounded_total = grand_total
		invoice.paid_amount        = grand_total   # negative = refund
		invoice.outstanding_amount = 0

		# Payment row: single row with negative amount = refund via same channel
		# The session summary SUM(p.amount) correctly nets this against sales
		if original_inv.payments:
			first_pay = original_inv.payments[0]
			invoice.append("payments", {
				"mode_of_payment": first_pay.mode_of_payment,
				"account":         first_pay.account,
				"amount":          grand_total,
				"default":         1,
			})
		else:
			fallback_account = _refund_account(
				original_order.payment_method, original_inv.company
			)
			if fallback_account:
				invoice.append("payments", {
					"mode_of_payment": original_order.payment_method or "Cash",
					"account":         fallback_account,
					"amount":          grand_total,
					"default":         1,
				})

		invoice.flags.ignore_permissions = True
		invoice.flags.ignore_mandatory   = True
		invoice.flags.ignore_validate    = True
		invoice.insert()
		invoice.submit()
		# on_submit → make_bundle_using_old_serial_batch_fields() creates the SBB
		# for batch items so stock is returned correctly when the session closes.

		return invoice.name

	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"POS Invoice return failed for Pharmacy Order {return_order.name}",
		)
		return None


def _refund_account(payment_method, company):
	"""Return the GL account for a refund, falling back to the company cash account."""
	if payment_method:
		acc = frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": payment_method, "company": company},
			"default_account",
		)
		if acc:
			return acc
	return (
		frappe.db.get_value("Company", company, "default_cash_account")
		or frappe.db.get_value(
			"Account",
			{"company": company, "account_type": "Cash", "is_group": 0},
			"name",
		)
	)


@frappe.whitelist()
def get_return_history(page=1, page_size=20):
	"""List all return orders."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	total = frappe.db.sql(
		"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE is_return = 1 AND docstatus < 2"
	)[0][0]

	rows = frappe.db.sql(
		"""
		SELECT name, posting_date, customer_name,
		       return_against, grand_total, payment_method, cashier, pos_invoice
		FROM `tabPharmacy Order`
		WHERE is_return = 1 AND docstatus < 2
		ORDER BY posting_date DESC, posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{"lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"returns": rows, "total": int(total), "page": page}
