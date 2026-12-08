import frappe
from frappe import _
from frappe.utils import cint, flt, today, now_datetime, nowtime, add_days


# Allowed state transitions per role
_TRANSITIONS = {
	"Draft": {
		"submit": "Pending Pick",        # → Pick desk
		"submit_no_pick": "Pending Review",
		"submit_direct": "Ready for Handover",
		"submit_complete": "Complete",
	},
	"Pending Pick":  {"claim":    "Picking"},
	"Picking":       {"complete": "Pending Review", "complete_no_review": "Ready for Handover"},
	"Pending Review":{"claim":    "Reviewing"},
	"Reviewing":     {"approve":  "Ready for Handover"},
	"Ready for Handover": {"claim": "Handover"},
	"Handover":      {"complete": "Complete"},
}

_ROLE_CAN_TRANSITION = {
	"submit":           ["Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"claim_pick":       ["Picker", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"claim_review":     ["Pharmacist", "Reviewer", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"claim_handover":   ["Handover Employee", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"complete_pick":    ["Picker", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"complete_review":  ["Pharmacist", "Reviewer", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
	"complete_handover":["Handover Employee", "Pharmacy Manager", "Pharmacy Owner", "System Manager"],
}


def _is_batch_tracked(item_code):
	"""Return True if the item has has_batch_no = 1 in the Item master."""
	return bool(frappe.db.get_value("Item", item_code, "has_batch_no"))


def _get_settings():
	try:
		s = frappe.get_single("Pharmacy Settings")
		return {
			"enable_pick_desk":    bool(s.enable_pick_desk),
			"enable_review_desk":  bool(s.enable_review_desk),
			"enable_handover_desk":bool(s.enable_handover_desk),
			"payment_collection_desk": s.payment_collection_desk or "POS",
			"default_warehouse":   s.default_warehouse or "",
			"default_customer":    s.default_customer or "",
			"currency_symbol":     s.currency_symbol or "₨",
			"default_pos_profile": getattr(s, "default_pos_profile", "") or "",
			"expiry_alert_days":   cint(getattr(s, "expiry_alert_days", 0)) or 30,
			"batch_selection_mode": getattr(s, "batch_selection_mode", "Manual") or "Manual",
		}
	except Exception:
		return {
			"enable_pick_desk": True, "enable_review_desk": True,
			"enable_handover_desk": True, "payment_collection_desk": "POS",
			"default_warehouse": "", "default_customer": "",
			"currency_symbol": "₨", "default_pos_profile": "",
			"expiry_alert_days": 30, "batch_selection_mode": "Manual",
		}


def _next_state_after_submit(settings):
	if settings["enable_pick_desk"]:
		return "Pending Pick"
	if settings["enable_review_desk"]:
		return "Pending Review"
	if settings["enable_handover_desk"]:
		return "Ready for Handover"
	return "Complete"


def _next_state_after_pick(settings):
	if settings["enable_review_desk"]:
		return "Pending Review"
	if settings["enable_handover_desk"]:
		return "Ready for Handover"
	return "Complete"


def _next_state_after_review(settings):
	if settings["enable_handover_desk"]:
		return "Ready for Handover"
	return "Complete"


def _get_or_create_walkin_customer():
	"""Return the Walk-in Customer name, creating it if it doesn't exist."""
	name = frappe.db.get_value("Customer", {"customer_name": "Walk-in Customer"}, "name")
	if name:
		return name
	doc = frappe.new_doc("Customer")
	doc.customer_name = "Walk-in Customer"
	doc.customer_type = "Individual"
	doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
	doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
	doc.flags.ignore_permissions = True
	doc.insert()
	return doc.name


@frappe.whitelist()
def create_order(items, customer=None, discount_percent=0, discount_amount=0, notes="", is_urgent=0, patient_type="Normal", patient_name="", doctor_name="", doctor_reg_no="", doctor_phone=""):
	"""Create a Pharmacy Order in Draft state."""
	items = frappe.parse_json(items) if isinstance(items, str) else items
	if not items:
		frappe.throw(_("No items in order"))

	settings = _get_settings()
	customer = customer or settings["default_customer"] or _get_or_create_walkin_customer()

	valid_types = ("Normal", "Emergency", "Elderly Person", "Disable Person")
	patient_type = patient_type if patient_type in valid_types else "Normal"

	doc = frappe.new_doc("Pharmacy Order")
	doc.customer = customer
	doc.posting_date = today()
	doc.posting_time = now_datetime().strftime("%H:%M:%S")
	doc.cashier = frappe.session.user
	doc.workflow_state = "Draft"
	doc.discount_percent = flt(discount_percent)
	doc.discount_amount = flt(discount_amount)
	doc.notes = notes
	doc.patient_type = patient_type
	doc.is_urgent = 1 if patient_type == "Emergency" else cint(is_urgent)
	doc.patient_name  = patient_name or ""
	doc.doctor_name   = doctor_name or ""
	doc.doctor_reg_no = doctor_reg_no or ""
	doc.doctor_phone  = doctor_phone or ""

	for item in items:
		item_code = item.get("item_code")
		batch_no  = (item.get("batch_no") or "").strip()

		if _is_batch_tracked(item_code):
			if not batch_no:
				frappe.throw(_(
					"Batch number is required for {0}. Please select a batch before completing the sale."
				).format(item.get("item_name") or item_code))
			if not frappe.db.exists("Batch", {"name": batch_no, "item": item_code}):
				frappe.throw(_(
					"Batch '{0}' does not belong to item '{1}'."
				).format(batch_no, item_code))

		doc.append("order_items", {
			"item_code":    item_code,
			"item_name":    item.get("item_name", ""),
			"generic_name": item.get("generic_name", ""),
			"dosage_form":  item.get("dosage_form", ""),
			"qty":          flt(item.get("qty", 1)),
			"rate":         flt(item.get("rate", 0)),
			"uom":          item.get("uom", "Nos"),
			"warehouse":    item.get("warehouse") or settings["default_warehouse"],
			"batch_no":     batch_no,
		})

	doc.flags.ignore_permissions = True
	doc.insert()
	return {"name": doc.name, "grand_total": doc.grand_total}


@frappe.whitelist()
def submit_order(name, payment_method="Cash", amount_paid=0):
	"""Move order from Draft → first workflow state; optionally collect payment at POS."""
	doc = frappe.get_doc("Pharmacy Order", name)
	if doc.workflow_state != "Draft":
		frappe.throw(_("Order {0} is not in Draft state").format(name))

	settings = _get_settings()
	next_state = _next_state_after_submit(settings)

	doc.payment_method = payment_method
	doc.amount_paid = flt(amount_paid)
	doc.change_amount = max(0, flt(amount_paid) - flt(doc.grand_total))
	doc.workflow_state = next_state
	doc.flags.ignore_permissions = True
	doc.save()

	# Create invoice at POS for cash/digital payments, and always for credit sales
	is_credit = (doc.payment_method or "").strip().lower() == "credit"
	if settings["payment_collection_desk"] == "POS" and (flt(amount_paid) > 0 or is_credit):
		invoice_name = _create_pos_invoice(doc)
		if invoice_name:
			doc.pos_invoice = invoice_name
			doc.save()

	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": doc.workflow_state}, after_commit=True)

	return {"name": doc.name, "workflow_state": doc.workflow_state, "grand_total": doc.grand_total}


@frappe.whitelist()
def advance_order(name, action):
	"""Advance a Pharmacy Order through its workflow. action = claim|complete|approve."""
	doc = frappe.get_doc("Pharmacy Order", name)
	_guard_orphan(doc)
	settings = _get_settings()
	state = doc.workflow_state
	user = frappe.session.user

	if state == "Pending Pick" and action == "claim":
		if doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice):
			frappe.throw(_(
				"Order {0} cannot be picked — its POS session is already closed."
			).format(doc.name))
		doc.workflow_state = "Picking"
		doc.picker = user
	elif state == "Picking" and action == "complete":
		doc.workflow_state = _next_state_after_pick(settings)
	elif state == "Pending Review" and action == "claim":
		if doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice):
			frappe.throw(_(
				"Order {0} cannot be reviewed — its POS session is already closed."
			).format(doc.name))
		doc.workflow_state = "Reviewing"
		doc.reviewer = user
	elif state == "Reviewing" and action == "approve":
		doc.workflow_state = _next_state_after_review(settings)
	elif state == "Ready for Handover" and action == "claim":
		doc.workflow_state = "Handover"
		doc.handover_by = user
	elif state == "Handover" and action == "complete":
		doc.workflow_state = "Complete"
	else:
		frappe.throw(_("Invalid action '{0}' for state '{1}'").format(action, state))

	doc.flags.ignore_permissions = True
	doc.save()

	# Create invoice on completion if not yet done
	if doc.workflow_state == "Complete" and not doc.pos_invoice:
		invoice_name = _create_pos_invoice(doc)
		if invoice_name:
			doc.pos_invoice = invoice_name
			doc.save()

	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": doc.workflow_state}, after_commit=True)

	return {"name": doc.name, "workflow_state": doc.workflow_state}


@frappe.whitelist()
def collect_payment_and_complete(name, payment_method, amount_paid, item_qtys=None):
	"""Collect payment and complete the order from any active desk stage."""
	doc = frappe.get_doc("Pharmacy Order", name)
	_guard_orphan(doc)
	_PAYABLE_STATES = ("Picking", "Reviewing", "Handover", "Ready for Handover")
	if doc.workflow_state not in _PAYABLE_STATES:
		frappe.throw(_("Order is not at a stage where payment can be collected"))

	if item_qtys:
		item_qtys = frappe.parse_json(item_qtys) if isinstance(item_qtys, str) else item_qtys
		for item in doc.order_items:
			new_qty = flt(item_qtys.get(item.item_code))
			if new_qty > 0:
				item.qty = new_qty
				item.amount = new_qty * flt(item.rate)
		subtotal = sum(flt(it.amount) for it in doc.order_items)
		doc.total = subtotal
		disc = flt(doc.discount_amount) if doc.discount_amount else subtotal * flt(doc.discount_percent) / 100
		doc.grand_total = max(0, subtotal - disc)

	doc.payment_method = payment_method
	doc.amount_paid = flt(amount_paid)
	doc.change_amount = max(0, flt(amount_paid) - flt(doc.grand_total))
	doc.workflow_state = "Complete"
	doc.flags.ignore_permissions = True
	doc.save()

	invoice_name = _create_pos_invoice(doc)
	if invoice_name:
		doc.pos_invoice = invoice_name
		doc.save()

	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": "Complete"}, after_commit=True)

	return {"name": doc.name, "pos_invoice": doc.pos_invoice, "change_amount": doc.change_amount}


@frappe.whitelist()
def approve_review(name, item_qtys=None):
	"""Approve a reviewing order. When item_qtys provided, update item quantities first."""
	doc = frappe.get_doc("Pharmacy Order", name)
	if doc.workflow_state != "Reviewing":
		frappe.throw(_("Order must be in Reviewing state to approve"))

	if item_qtys:
		item_qtys = frappe.parse_json(item_qtys) if isinstance(item_qtys, str) else item_qtys
		for item in doc.order_items:
			new_qty = flt(item_qtys.get(item.item_code))
			if new_qty > 0:
				item.qty = new_qty
				item.amount = new_qty * flt(item.rate)

		# Recalculate totals
		subtotal = sum(flt(it.amount) for it in doc.order_items)
		doc.total = subtotal
		disc = flt(doc.discount_amount) if doc.discount_amount else subtotal * flt(doc.discount_percent) / 100
		doc.grand_total = max(0, subtotal - disc)

	settings = _get_settings()
	doc.workflow_state = _next_state_after_review(settings)
	doc.flags.ignore_permissions = True
	doc.save()

	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": doc.workflow_state}, after_commit=True)

	return {"name": doc.name, "workflow_state": doc.workflow_state, "grand_total": doc.grand_total}


@frappe.whitelist()
def send_for_rectification(name, desk, note=""):
	"""Send a Picking/Reviewing order back to the cashier for item correction."""
	doc = frappe.get_doc("Pharmacy Order", name)
	allowed = {"pick": "Picking", "review": "Reviewing"}
	if doc.workflow_state != allowed.get(desk):
		frappe.throw(_("Cannot send for rectification from state '{0}'").format(doc.workflow_state))

	if doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice):
		frappe.throw(_(
			"This order cannot be sent for rectification because its POS session is already closed. "
			"Please contact a manager to handle corrections outside the system."
		))

	doc.workflow_state     = "Needs Rectification"
	doc.rectification_desk = desk
	doc.rectification_note = (note or "").strip()
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": "Needs Rectification"}, after_commit=True)
	return {"name": doc.name}


@frappe.whitelist()
def get_rectification_orders():
	"""Return orders awaiting cashier rectification, with session_closed flag."""
	orders = frappe.db.sql("""
		SELECT name, customer_name, grand_total, rectification_desk,
		       rectification_note, posting_date, posting_time, pos_invoice,
		       (SELECT COUNT(*) FROM `tabPharmacy Order Item`
		        WHERE parent = o.name) AS item_count
		FROM `tabPharmacy Order` o
		WHERE workflow_state = 'Needs Rectification' AND docstatus < 2
		ORDER BY posting_date ASC, posting_time ASC
	""", as_dict=True)

	inv_names = [o.pos_invoice for o in orders if o.pos_invoice]
	closed_invs = set()
	if inv_names:
		try:
			rows = frappe.db.sql("""
				SELECT DISTINCT pir.pos_invoice
				FROM `tabPOS Invoice Reference` pir
				INNER JOIN `tabPOS Closing Entry` pce ON pce.name = pir.parent
				WHERE pir.pos_invoice IN %(invs)s AND pce.docstatus = 1
			""", {"invs": inv_names}, as_dict=True)
			closed_invs = {r.pos_invoice for r in rows}
		except Exception:
			pass

	return [o for o in orders if not (o.pos_invoice and o.pos_invoice in closed_invs)]


@frappe.whitelist()
def save_rectified_order(name, items, discount_percent=0, discount_amount=0):
	"""Update items on a rectified order and return it to its originating desk."""
	doc = frappe.get_doc("Pharmacy Order", name)
	if doc.workflow_state != "Needs Rectification":
		frappe.throw(_("Order {0} is not in Needs Rectification state").format(name))

	items = frappe.parse_json(items) if isinstance(items, str) else items
	if not items:
		frappe.throw(_("No items provided"))

	if doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice):
		frappe.throw(_(
			"This order cannot be rectified because its POS session is already closed. "
			"Please contact a manager to handle corrections outside the system."
		))

	settings = _get_settings()

	# Replace items
	doc.order_items = []
	for item in items:
		doc.append("order_items", {
			"item_code":  item["item_code"],
			"item_name":  item.get("item_name") or frappe.db.get_value("Item", item["item_code"], "item_name") or item["item_code"],
			"qty":        flt(item["qty"]),
			"rate":       flt(item["rate"]),
			"amount":     flt(item["qty"]) * flt(item["rate"]),
			"uom":        item.get("uom") or "Nos",
			"warehouse":  item.get("warehouse") or settings["default_warehouse"],
			"batch_no":   item.get("batch_no") or "",
		})

	# Recalculate totals
	subtotal  = sum(flt(i.amount) for i in doc.order_items)
	disc_pct  = flt(discount_percent)
	disc_amt  = flt(discount_amount) if flt(discount_amount) else subtotal * disc_pct / 100
	doc.discount_percent = disc_pct
	doc.discount_amount  = disc_amt
	doc.total            = subtotal
	doc.grand_total      = max(0, subtotal - disc_amt)

	# Return to originating desk (preserve note so the desk can see what was fixed)
	next_state = "Pending Pick" if doc.rectification_desk == "pick" else "Pending Review"
	doc.workflow_state     = next_state
	doc.rectification_desk = ""
	doc.flags.ignore_permissions = True
	doc.save()

	# Amend POS Invoice if one exists (session already confirmed open above)
	if doc.pos_invoice and not _is_pos_session_closed(doc.pos_invoice):
		new_inv = _amend_pos_invoice(doc)
		if new_inv:
			doc.pos_invoice = new_inv
			doc.save()

	frappe.publish_realtime("pharmacy_desk_update",
		{"order": doc.name, "state": next_state}, after_commit=True)

	return {"name": doc.name, "workflow_state": next_state, "grand_total": doc.grand_total}


def _is_pos_session_closed(invoice_name):
	"""Return True if the POS session covering this POS Invoice is already closed.
	Sales Invoices (credit sales) are never session-bound — always returns False for them.
	"""
	if not invoice_name:
		return False
	# Sales Invoices are not part of any POS session
	if not frappe.db.exists("POS Invoice", invoice_name):
		return False
	try:
		closed = frappe.db.sql("""
			SELECT 1 FROM `tabPOS Invoice Reference` pir
			INNER JOIN `tabPOS Closing Entry` pce ON pce.name = pir.parent
			WHERE pir.pos_invoice = %(inv)s AND pce.docstatus = 1
			LIMIT 1
		""", {"inv": invoice_name})
		return bool(closed)
	except Exception:
		return False  # table may not exist in all ERPNext versions


def _amend_pos_invoice(order):
	"""Cancel and amend the linked POS Invoice with updated items. Returns new invoice name."""
	if not frappe.db.exists("POS Invoice", order.pos_invoice):
		return None  # credit sales store a Sales Invoice here — not amendable via this path
	try:
		old_inv = frappe.get_doc("POS Invoice", order.pos_invoice)
		if old_inv.docstatus != 1:
			return None

		old_inv.flags.ignore_permissions = True
		old_inv.cancel()

		new_inv = frappe.copy_doc(old_inv)
		new_inv.amended_from = old_inv.name
		new_inv.docstatus    = 0
		new_inv.posting_date = order.posting_date
		new_inv.posting_time = order.posting_time

		settings         = _get_settings()
		company          = old_inv.company
		default_wh       = _get_default_warehouse(company, settings)
		income_account   = old_inv.items[0].income_account if old_inv.items else None

		new_inv.items = []
		subtotal = flt(0)
		for oi in order.order_items:
			wh        = oi.warehouse or _item_warehouse(oi.item_code, company, default_wh)
			item_name = oi.item_name or frappe.db.get_value("Item", oi.item_code, "item_name") or oi.item_code
			qty       = flt(oi.qty)
			rate      = flt(oi.rate)
			amount    = qty * rate
			batch_no  = (oi.batch_no or "").strip() or None
			subtotal += amount
			item_row = {
				"item_code":         oi.item_code,
				"item_name":         item_name,
				"description":       item_name,
				"qty":               qty,
				"rate":              rate,
				"price_list_rate":   rate,
				"amount":            amount,
				"base_rate":         rate,
				"base_amount":       amount,
				"net_rate":          rate,
				"net_amount":        amount,
				"conversion_factor": 1.0,
				"uom":               oi.uom or "Nos",
				"stock_uom":         oi.uom or "Nos",
				"warehouse":         wh,
				"income_account":    income_account,
				"batch_no":          batch_no,
			}
			if batch_no:
				item_row["use_serial_batch_fields"] = 1
			new_inv.append("items", item_row)

		grand_total = flt(order.grand_total) or max(0, subtotal - flt(order.discount_amount))
		if flt(order.discount_amount) > 0:
			new_inv.discount_amount   = flt(order.discount_amount)
			new_inv.apply_discount_on = "Grand Total"

		new_inv.total              = subtotal
		new_inv.net_total          = subtotal
		new_inv.base_total         = subtotal
		new_inv.base_net_total     = subtotal
		new_inv.grand_total        = grand_total
		new_inv.base_grand_total   = grand_total
		new_inv.rounded_total      = grand_total
		new_inv.base_rounded_total = grand_total
		new_inv.paid_amount        = grand_total
		new_inv.outstanding_amount = 0

		new_inv.payments = []
		payment_account  = _get_payment_account(order.payment_method, company)
		if order.payment_method and payment_account:
			new_inv.append("payments", {
				"mode_of_payment": order.payment_method,
				"account":         payment_account,
				"amount":          grand_total,
				"default":         1,
			})

		new_inv.update_stock             = 1
		new_inv.flags.ignore_permissions = True
		new_inv.flags.ignore_mandatory   = True
		new_inv.flags.ignore_validate    = True
		new_inv.insert()
		new_inv.submit()
		return new_inv.name

	except Exception:
		frappe.log_error(frappe.get_traceback(), f"POS Invoice amendment failed for {order.name}")
		return None


@frappe.whitelist()
def cancel_order(name, reason=""):
	doc = frappe.get_doc("Pharmacy Order", name)
	if doc.workflow_state == "Cancelled":
		frappe.throw(_("Order {0} is already cancelled").format(doc.name))
	# ERPNext principle: a submitted POS Invoice remains cancellable until the
	# POS Closing Entry consolidates it. Once consolidated, the sale is locked
	# in and the right remedy is a return (credit note), not a cancellation.
	if doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice):
		frappe.throw(_(
			"Order {0} cannot be cancelled — its POS session is already closed. "
			"Process a return instead."
		).format(doc.name))
	# Blocking: if a return has already been raised against this order, the
	# books are no longer in a clean pre-sale state — cancelling would leave
	# an orphan credit note. Force the user to reverse the return first.
	if frappe.db.exists("Pharmacy Order", {"return_against": doc.name, "workflow_state": "Complete"}):
		frappe.throw(_(
			"Order {0} has returns against it — cancel/reverse those first."
		).format(doc.name))

	# Before POS Closing: cancel the linked POS Invoice so stock + GL entries are
	# reversed exactly as native ERPNext POS does on invoice cancellation.
	# Credit sales (Sales Invoice linked here) are left alone — cancelling a
	# submitted Sales Invoice has stricter accounting implications.
	if doc.pos_invoice and frappe.db.exists("POS Invoice", doc.pos_invoice):
		try:
			inv = frappe.get_doc("POS Invoice", doc.pos_invoice)
			if inv.docstatus == 1:
				inv.flags.ignore_permissions = True
				inv.cancel()
		except Exception:
			frappe.log_error(
				frappe.get_traceback(),
				f"POS Invoice cancel failed for Pharmacy Order {doc.name}",
			)
			frappe.throw(_(
				"Could not cancel the linked POS Invoice {0}. "
				"Please check the error log."
			).format(doc.pos_invoice))

	doc.workflow_state = "Cancelled"
	doc.cancelled_reason = reason
	doc.flags.ignore_permissions = True
	doc.save()
	return {"name": doc.name}


@frappe.whitelist()
def get_pending_orders(desk, page=1, page_size=20):
	"""Return orders for a specific workflow desk."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 50)
	offset = (page - 1) * page_size

	state_map = {
		"pick":     ("Pending Pick", "Picking"),
		"review":   ("Pending Review", "Reviewing"),
		"handover": ("Ready for Handover", "Handover"),
	}
	states = state_map.get(desk)
	if not states:
		frappe.throw(_("Invalid desk: {0}").format(desk))

	where = "workflow_state IN %(states)s AND docstatus < 2"
	values = {"states": states, "limit": page_size, "offset": offset}

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE {where}", values
	)[0][0]

	orders = frappe.db.sql(
		f"""
		SELECT name, customer, customer_name, workflow_state,
		       posting_date, posting_time, grand_total, is_urgent, patient_type,
		       cashier, picker, reviewer, handover_by, payment_method, pos_invoice,
		       (SELECT COUNT(*) FROM `tabPharmacy Order Item` WHERE parent=o.name) AS item_count
		FROM `tabPharmacy Order` o
		WHERE {where}
		ORDER BY is_urgent DESC, posting_date ASC, posting_time ASC
		LIMIT %(limit)s OFFSET %(offset)s
		""",
		values,
		as_dict=True,
	)

	# Batch-check which orders have a closed POS session
	inv_names = [o.pos_invoice for o in orders if o.pos_invoice]
	closed_invs = set()
	if inv_names:
		try:
			rows = frappe.db.sql("""
				SELECT DISTINCT pir.pos_invoice
				FROM `tabPOS Invoice Reference` pir
				INNER JOIN `tabPOS Closing Entry` pce ON pce.name = pir.parent
				WHERE pir.pos_invoice IN %(invs)s AND pce.docstatus = 1
			""", {"invs": inv_names}, as_dict=True)
			closed_invs = {r.pos_invoice for r in rows}
		except Exception:
			pass

	for o in orders:
		o["session_closed"] = bool(o.pos_invoice and o.pos_invoice in closed_invs)

	# Orphan detection: an order is "orphaned" when the cashier who created it
	# no longer has an Open POS Opening Entry that could cover it. This happens
	# after a POS Closing Entry is created while the order was still queued.
	_annotate_orphans(orders)

	return {"orders": orders, "total": int(total), "page": page}


# ─── Orphan detection (session closed, order still in queue) ─────────────── #

def _annotate_orphans(orders):
	"""Set `session_orphaned` on each order dict based on its cashier's current
	POS Opening Entry status.

	Heuristic (keeps runtime O(n) via a single bulk query):
	  For every distinct cashier in the result set, fetch the latest POS Opening
	  Entry. If none exists in Open status, every in-flight order under that
	  cashier is orphaned. (An order sitting in Pick/Review/Handover cannot be
	  invoiced into a Closed session; accounting integrity requires it to be
	  resolved via Void or Convert-to-Sales-Invoice.)
	"""
	cashiers = {o.cashier for o in orders if o.get("cashier")}
	open_sessions = set()
	if cashiers:
		try:
			rows = frappe.db.sql(
				"""
				SELECT user FROM `tabPOS Opening Entry`
				WHERE user IN %(users)s AND status = 'Open' AND docstatus = 1
				""",
				{"users": tuple(cashiers)},
				as_dict=True,
			)
			open_sessions = {r.user for r in rows}
		except Exception:
			# Table missing in some non-ERPNext installs — be conservative.
			open_sessions = cashiers
	for o in orders:
		# Skip terminal states (shouldn't be in the queue list, but defensive).
		if o.workflow_state in ("Complete", "Cancelled"):
			o["session_orphaned"] = False
			continue
		o["session_orphaned"] = bool(o.get("cashier") and o["cashier"] not in open_sessions)


def _is_order_orphaned(doc):
	"""Single-order orphan check used by guards in advance/cancel/complete paths."""
	if doc.workflow_state in ("Draft", "Complete", "Cancelled"):
		return False
	if not doc.cashier:
		return False
	try:
		return not bool(frappe.db.exists(
			"POS Opening Entry",
			{"user": doc.cashier, "status": "Open", "docstatus": 1},
		))
	except Exception:
		return False


def _guard_orphan(doc):
	"""Reject any desk action on an orphaned order with a clear remediation hint."""
	if _is_order_orphaned(doc):
		frappe.throw(_(
			"Order {0} belongs to a closed POS session. "
			"Resolve it (Void or Convert to Sales Invoice) before continuing."
		).format(doc.name), frappe.ValidationError)


# ─── Desk ⇄ workflow-state maps (shared) ──────────────────────────────────── #
# Pending = waiting to be claimed, Active = currently being worked. We treat
# both as "queued" for the purpose of close-blocking and desk banners.
_DESK_STATES = {
	"pick":     ("Pending Pick",       "Picking"),
	"review":   ("Pending Review",     "Reviewing"),
	"handover": ("Ready for Handover", "Handover"),
}
_ALL_QUEUE_STATES = tuple(s for pair in _DESK_STATES.values() for s in pair)


def _desk_flag(desk, settings=None):
	"""Return True if the given desk is enabled in Pharmacy Settings."""
	settings = settings or _get_settings()
	return {
		"pick":     settings["enable_pick_desk"],
		"review":   settings["enable_review_desk"],
		"handover": settings["enable_handover_desk"],
	}.get(desk, True)


def _next_state_from(current_state, settings=None):
	"""Return the state an order should land in when its current desk is skipped."""
	settings = settings or _get_settings()
	if current_state in ("Pending Pick", "Picking"):
		return _next_state_after_pick(settings)
	if current_state in ("Pending Review", "Reviewing"):
		return _next_state_after_review(settings)
	if current_state in ("Ready for Handover", "Handover"):
		# No further desk — completion is handled by payment/handover action,
		# so we shouldn't silently mark these Complete here.
		return "Ready for Handover"
	return current_state


def _in_flight_for_session(opening_entry_name):
	"""Orders belonging to a POS session that haven't yet produced a submitted invoice.

	We scope by cashier (= opening entry user) AND timestamp window (posting_date/time
	>= session's period_start_date). Orders with a pos_invoice that is already part of
	the session reconciliation are ignored.
	"""
	if not opening_entry_name:
		return []
	try:
		entry = frappe.get_doc("POS Opening Entry", opening_entry_name)
	except frappe.DoesNotExistError:
		return []

	rows = frappe.db.sql(
		"""
		SELECT name, customer, customer_name, workflow_state, is_urgent,
		       posting_date, posting_time, grand_total, payment_method,
		       cashier, picker, reviewer, handover_by, pos_invoice
		FROM `tabPharmacy Order`
		WHERE workflow_state IN %(states)s
		  AND docstatus < 2
		  AND cashier = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
		  AND (
		        pos_invoice IS NULL
		     OR pos_invoice = ''
		     OR NOT EXISTS (
		          SELECT 1 FROM `tabPOS Invoice Reference` pir
		          INNER JOIN `tabPOS Closing Entry` pce ON pce.name = pir.parent
		          WHERE pir.pos_invoice = `tabPharmacy Order`.pos_invoice
		            AND pce.docstatus = 1
		     )
		  )
		ORDER BY is_urgent DESC, posting_date ASC, posting_time ASC
		""",
		{
			"states": _ALL_QUEUE_STATES,
			"user":   entry.user,
			"start":  entry.period_start_date,
		},
		as_dict=True,
	)
	# Annotate the desk each order belongs to so the UI can link straight to it.
	for r in rows:
		if r.workflow_state in ("Pending Pick", "Picking"):
			r["desk"] = "pick"
		elif r.workflow_state in ("Pending Review", "Reviewing"):
			r["desk"] = "review"
		else:
			r["desk"] = "handover"
	return rows


@frappe.whitelist()
def get_close_blockers(opening_entry):
	"""Return the queue of in-flight orders that would be orphaned by closing this session."""
	rows = _in_flight_for_session(opening_entry)
	return {
		"blockers": rows,
		"count":    len(rows),
		"by_desk":  {
			"pick":     sum(1 for r in rows if r["desk"] == "pick"),
			"review":   sum(1 for r in rows if r["desk"] == "review"),
			"handover": sum(1 for r in rows if r["desk"] == "handover"),
		},
	}


@frappe.whitelist()
def get_disabled_desk_backlog():
	"""For each currently-disabled desk, count orders still sitting in its states.

	Powers the "Desk disabled for new orders — N legacy remain" banner on each
	desk page, plus the admin Drain button.
	"""
	settings = _get_settings()
	out = {}
	for desk, states in _DESK_STATES.items():
		enabled = _desk_flag(desk, settings)
		count = 0
		if not enabled:
			count = frappe.db.count(
				"Pharmacy Order",
				{"workflow_state": ("in", list(states)), "docstatus": ("<", 2)},
			)
		out[desk] = {"enabled": bool(enabled), "legacy_count": int(count)}
	return out


@frappe.whitelist()
def drain_disabled_desk(desk):
	"""Admin action: advance every order in a disabled desk's states to the next
	enabled stage. Roles: Pharmacy Manager / Owner / System Manager.
	"""
	if desk not in _DESK_STATES:
		frappe.throw(_("Invalid desk: {0}").format(desk))

	roles = set(frappe.get_roles(frappe.session.user))
	if not (roles & {"Pharmacy Manager", "Pharmacy Owner", "System Manager"}):
		frappe.throw(_("Only Pharmacy Manager/Owner may drain a desk."), frappe.PermissionError)

	settings = _get_settings()
	if _desk_flag(desk, settings):
		frappe.throw(_("Cannot drain — {0} desk is currently enabled.").format(desk))

	states = _DESK_STATES[desk]
	names = frappe.get_all(
		"Pharmacy Order",
		filters={"workflow_state": ("in", list(states)), "docstatus": ("<", 2)},
		pluck="name",
	)

	moved = 0
	skipped = 0
	for name in names:
		try:
			doc = frappe.get_doc("Pharmacy Order", name)
			nxt = _next_state_from(doc.workflow_state, settings)
			if nxt == doc.workflow_state:
				skipped += 1
				continue
			doc.workflow_state = nxt
			# Clear in-progress claim fields so the next desk doesn't inherit stale
			# ownership; the next worker will re-claim naturally.
			if desk == "pick":
				doc.picker = None
			elif desk == "review":
				doc.reviewer = None
			elif desk == "handover":
				doc.handover_by = None
			doc.flags.ignore_permissions = True
			doc.save()
			moved += 1
		except Exception as exc:
			frappe.log_error(
				frappe.get_traceback(),
				f"drain_disabled_desk failed for {name}: {exc}",
			)
			skipped += 1

	frappe.db.commit()
	return {"moved": moved, "skipped": skipped, "desk": desk}


@frappe.whitelist()
def void_queue_order(name, reason=""):
	"""Thin wrapper over cancel_order used by the close-shift resolve modal."""
	reason = (reason or "Voided from close-shift resolve-queue").strip()
	return cancel_order(name, reason=reason)


@frappe.whitelist()
def get_orphan_counts():
	"""Return orphan counts per desk — powers the "N orphan(s)" chip at the
	top of each desk page."""
	rows = frappe.db.sql(
		"""
		SELECT o.workflow_state, o.cashier
		FROM `tabPharmacy Order` o
		WHERE o.workflow_state IN %(states)s AND o.docstatus < 2 AND o.cashier IS NOT NULL
		""",
		{"states": _ALL_QUEUE_STATES},
		as_dict=True,
	)
	if not rows:
		return {"pick": 0, "review": 0, "handover": 0, "total": 0}
	cashiers = {r.cashier for r in rows if r.cashier}
	open_users = set()
	try:
		open_rows = frappe.db.sql(
			"""
			SELECT user FROM `tabPOS Opening Entry`
			WHERE user IN %(users)s AND status = 'Open' AND docstatus = 1
			""",
			{"users": tuple(cashiers)},
			as_dict=True,
		)
		open_users = {r.user for r in open_rows}
	except Exception:
		pass

	buckets = {"pick": 0, "review": 0, "handover": 0}
	for r in rows:
		if r.cashier in open_users:
			continue
		if r.workflow_state in ("Pending Pick", "Picking"):
			buckets["pick"] += 1
		elif r.workflow_state in ("Pending Review", "Reviewing"):
			buckets["review"] += 1
		else:
			buckets["handover"] += 1
	buckets["total"] = sum(buckets.values())
	return buckets


@frappe.whitelist()
def resolve_orphan_order(name, action, approver_user=None, approver_pin=None, notes=""):
	"""Resolve a Pharmacy Order whose originating POS session is already closed.

	action:
	  - "void"                     → cancel the order (any staff, logged).
	  - "convert_to_sales_invoice" → create a non-POS Sales Invoice for the order's
	                                  items and mark the order Complete.
	                                  Requires Pharmacy Manager/Owner/System Manager
	                                  + a verified supervisor PIN.
	"""
	doc = frappe.get_doc("Pharmacy Order", name)
	if not _is_order_orphaned(doc):
		frappe.throw(_("Order {0} is not orphaned — use the desk's normal flow.").format(doc.name))
	if doc.workflow_state == "Cancelled":
		frappe.throw(_("Order {0} is already cancelled.").format(doc.name))

	action = (action or "").strip().lower()
	if action not in ("void", "convert_to_sales_invoice"):
		frappe.throw(_("Invalid resolve action: {0}").format(action))

	if action == "void":
		reason = (notes or "Orphaned — POS session closed").strip()
		return {
			"action": "void",
			"result": cancel_order(doc.name, reason=reason),
		}

	# Convert path — Manager + supervisor PIN.
	roles = set(frappe.get_roles())
	if not (roles & {"Pharmacy Manager", "Pharmacy Owner", "System Manager"}):
		frappe.throw(_("Only Pharmacy Manager/Owner may convert orphans to Sales Invoice."), frappe.PermissionError)
	if not approver_user or not approver_pin:
		frappe.throw(_("Supervisor PIN approval is required to convert an orphan to a Sales Invoice."))

	from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
	verify_supervisor_pin(
		approver=approver_user,
		pin=approver_pin,
		action="Orphan → Sales Invoice",
		shift=None,
		context_amount=flt(doc.grand_total),
		notes=f"order={doc.name} previous_cashier={doc.cashier} notes={notes or ''}",
	)

	# Reuse the credit-sale Sales Invoice builder — it already handles items,
	# warehouse resolution, price list currency, batch numbers and totals.
	si_name = _create_sales_invoice_for_credit(doc)
	if not si_name:
		frappe.throw(_(
			"Sales Invoice creation failed. See the Error Log for details, "
			"or Void the order and re-enter it through POS."
		))

	doc.pos_invoice      = si_name  # Sales Invoice stored in the same link field
	doc.workflow_state   = "Complete"
	doc.payment_method   = doc.payment_method or "Credit"
	append_note = (doc.notes or "").rstrip()
	stamp = f"[Resolved as Sales Invoice {si_name} — orphaned session, approver {approver_user}]"
	doc.notes = f"{append_note}\n{stamp}".strip() if append_note else stamp
	doc.flags.ignore_permissions = True
	doc.save()

	return {
		"action":        "convert_to_sales_invoice",
		"sales_invoice": si_name,
		"order":         doc.name,
	}


@frappe.whitelist()
def get_order_counts():
	"""Return badge counts for each desk — used by sidebar and dashboard."""
	rows = frappe.db.sql(
		"""
		SELECT workflow_state, COUNT(*) AS cnt
		FROM `tabPharmacy Order`
		WHERE workflow_state IN (
		  'Pending Pick','Picking',
		  'Pending Review','Reviewing',
		  'Ready for Handover','Handover'
		) AND docstatus < 2
		GROUP BY workflow_state
		""",
		as_dict=True,
	)
	counts = {r.workflow_state: r.cnt for r in rows}
	return {
		"pick":     counts.get("Pending Pick", 0) + counts.get("Picking", 0),
		"review":   counts.get("Pending Review", 0) + counts.get("Reviewing", 0),
		"handover": counts.get("Ready for Handover", 0) + counts.get("Handover", 0),
	}


@frappe.whitelist()
def get_sales_summary(date_from=None, date_to=None):
	"""Return today's sales summary for the dashboard."""
	date_from = date_from or today()
	date_to = date_to or today()
	sym = _get_settings()["currency_symbol"]

	rows = frappe.db.sql(
		"""
		SELECT COUNT(*) AS total_orders,
		       COALESCE(SUM(grand_total), 0) AS total_sales,
		       COUNT(CASE WHEN workflow_state='Complete' THEN 1 END) AS completed,
		       COUNT(CASE WHEN workflow_state NOT IN ('Complete','Cancelled','Draft') THEN 1 END) AS pending
		FROM `tabPharmacy Order`
		WHERE posting_date BETWEEN %(d1)s AND %(d2)s AND docstatus < 2
		""",
		{"d1": date_from, "d2": date_to},
		as_dict=True,
	)
	r = rows[0] if rows else {}
	return {
		"total_orders":  cint(r.get("total_orders", 0)),
		"total_sales":   flt(r.get("total_sales", 0)),
		"completed":     cint(r.get("completed", 0)),
		"pending":       cint(r.get("pending", 0)),
		"currency_symbol": sym,
	}


@frappe.whitelist()
def get_orders(search="", page=1, page_size=20, status="", date_from=None, date_to=None, type=""):
	"""List Pharmacy Orders for Sales History page with filters.

	type: "" | "all" → all orders, "sale" → only non-return orders,
	      "return" → only return orders.
	"""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	conds = ["docstatus < 2", "posting_date BETWEEN %(d1)s AND %(d2)s"]
	vals = {"d1": date_from, "d2": date_to, "lim": page_size, "off": offset}

	if search:
		conds.append("(name LIKE %(sq)s OR customer_name LIKE %(sq)s OR return_against LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"
	if status:
		conds.append("workflow_state = %(wfst)s")
		vals["wfst"] = status
	if type == "sale":
		conds.append("(is_return IS NULL OR is_return = 0)")
	elif type == "return":
		conds.append("is_return = 1")

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT o.name, o.posting_date, o.posting_time, o.customer_name, o.grand_total,
		       o.payment_method, o.workflow_state, o.cashier, o.is_urgent, o.patient_type,
		       o.is_return, o.return_against, o.pos_invoice,
		       ABS(COALESCE((
		         SELECT SUM(grand_total) FROM `tabPharmacy Order`
		         WHERE return_against = o.name AND workflow_state = 'Complete'
		       ), 0)) AS returned_amount
		FROM `tabPharmacy Order` o
		WHERE {where}
		ORDER BY o.posting_date DESC, o.posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		vals,
		as_dict=True,
	)

	inv_names = [r.pos_invoice for r in rows if r.pos_invoice]
	closed_invs = set()
	if inv_names:
		try:
			closed_rows = frappe.db.sql("""
				SELECT DISTINCT pir.pos_invoice
				FROM `tabPOS Invoice Reference` pir
				INNER JOIN `tabPOS Closing Entry` pce ON pce.name = pir.parent
				WHERE pir.pos_invoice IN %(invs)s AND pce.docstatus = 1
			""", {"invs": inv_names}, as_dict=True)
			closed_invs = {r.pos_invoice for r in closed_rows}
		except Exception:
			pass
	for r in rows:
		r["session_closed"] = bool(r.pos_invoice and r.pos_invoice in closed_invs)

	return {"orders": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_recent_orders(limit=10):
	"""Return recent orders for the dashboard."""
	return frappe.db.sql(
		"""
		SELECT name, customer_name, workflow_state, grand_total,
		       posting_date, posting_time, payment_method
		FROM `tabPharmacy Order`
		WHERE docstatus < 2
		ORDER BY creation DESC
		LIMIT %(limit)s
		""",
		{"limit": cint(limit)},
		as_dict=True,
	)


@frappe.whitelist()
def get_item_price(item_code, qty=1, warehouse=""):
	"""Return selling rate and stock for a medicine."""
	item = frappe.db.get_value(
		"Item", item_code,
		["name", "item_name", "standard_rate", "stock_uom",
		 "generic_name", "dosage_form", "requires_prescription",
		 "is_medicine"],
		as_dict=True,
	)
	if not item:
		frappe.throw(_("Item not found: {0}").format(item_code))

	stock = 0
	if warehouse:
		stock = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty") or 0
	else:
		result = frappe.db.sql(
			"SELECT COALESCE(SUM(actual_qty),0) FROM `tabBin` WHERE item_code=%(ic)s",
			{"ic": item_code},
		)
		stock = flt(result[0][0]) if result else 0

	return {
		"item_code":   item.name,
		"item_name":   item.item_name,
		"rate":        flt(item.standard_rate),
		"uom":         item.stock_uom,
		"stock":       flt(stock),
		"generic_name":    item.get("generic_name", ""),
		"dosage_form":     item.get("dosage_form", ""),
		"requires_prescription": bool(item.get("requires_prescription")),
	}


@frappe.whitelist()
def get_order_detail(name):
	"""Return full detail of a single Pharmacy Order for the sales history modal."""
	doc = frappe.get_doc("Pharmacy Order", name)

	returned_amount = flt(frappe.db.sql(
		"""SELECT COALESCE(ABS(SUM(grand_total)), 0)
		   FROM `tabPharmacy Order`
		   WHERE return_against = %s AND workflow_state = 'Complete'""",
		doc.name,
	)[0][0])

	# Batch-fetch barcodes and resolve empty item names in one pass
	item_codes = [i.item_code for i in doc.order_items]
	barcode_map = {}
	item_name_map = {}
	expiry_map = {}
	if item_codes:
		for row in frappe.db.sql(
			"SELECT parent, barcode FROM `tabItem Barcode` WHERE parent IN %(codes)s",
			{"codes": item_codes}, as_dict=True
		):
			barcode_map.setdefault(row.parent, []).append(row.barcode)
		for row in frappe.db.sql(
			"SELECT name, item_name FROM `tabItem` WHERE name IN %(codes)s",
			{"codes": item_codes}, as_dict=True
		):
			item_name_map[row.name] = row.item_name
		try:
			for row in frappe.db.sql(
				"""SELECT item, MIN(expiry_date) AS nearest_expiry
				   FROM `tabBatch`
				   WHERE item IN %(codes)s AND expiry_date IS NOT NULL AND batch_qty > 0
				   GROUP BY item""",
				{"codes": item_codes}, as_dict=True
			):
				expiry_map[row.item] = str(row.nearest_expiry) if row.nearest_expiry else ""
		except Exception:
			pass

	session_closed = bool(doc.pos_invoice and _is_pos_session_closed(doc.pos_invoice))

	return {
		"name":             doc.name,
		"creation":         str(doc.creation),
		"posting_date":     str(doc.posting_date) if doc.posting_date else "",
		"posting_time":     str(doc.posting_time) if doc.posting_time else "",
		"status":           doc.workflow_state,
		"customer":         doc.customer_name or doc.customer,
		"payment_method":   doc.payment_method,
		"discount_amount":  flt(doc.discount_amount),
		"grand_total":      flt(doc.grand_total),
		"amount_paid":      flt(doc.amount_paid),
		"change_amount":    flt(doc.change_amount),
		"patient_type":     doc.patient_type or "Normal",
		"is_urgent":        cint(doc.is_urgent),
		"is_return":        cint(doc.is_return),
		"return_against":   doc.return_against or "",
		"returned_amount":  returned_amount,
		"pos_invoice":      doc.pos_invoice or "",
		"session_closed":   session_closed,
		"rectification_note": doc.rectification_note or "",
		"rectification_desk": doc.rectification_desk or "",
		"notes":            doc.notes or "",
		"patient_name":     getattr(doc, "patient_name", "") or "",
		"doctor_name":      doc.doctor_name or "",
		"doctor_reg_no":    doc.doctor_reg_no or "",
		"doctor_phone":     doc.doctor_phone or "",
		"items": [
			{
				"item_code":           i.item_code,
				"item_name":           i.item_name or item_name_map.get(i.item_code) or i.item_code,
				"qty":                 flt(i.qty),
				"uom":                 i.uom or "",
				"rate":                flt(i.rate),
				"amount":              flt(i.amount),
				"batch_no":            i.batch_no or "",
				"barcodes":            barcode_map.get(i.item_code, []),
				"nearest_expiry_date": expiry_map.get(i.item_code, ""),
			}
			for i in doc.order_items
		],
	}


def _get_default_warehouse(company, settings):
	"""Return the best available warehouse: settings → item-default → Stores-type → any non-transit."""
	if settings["default_warehouse"]:
		return settings["default_warehouse"]
	# Prefer a Stores-type warehouse over transit/asset warehouses
	wh = frappe.db.get_value(
		"Warehouse",
		{"company": company, "is_group": 0, "disabled": 0, "warehouse_type": "Stores"},
		"name",
	)
	if wh:
		return wh
	# Any non-transit warehouse for this company
	wh = frappe.db.get_value(
		"Warehouse",
		{"company": company, "is_group": 0, "disabled": 0,
		 "warehouse_type": ["not in", ["Transit", "Procurement"]]},
		"name",
		order_by="creation asc",
	)
	if wh:
		return wh
	# Last resort: any non-group warehouse
	return frappe.db.get_value(
		"Warehouse", {"is_group": 0, "disabled": 0}, "name", order_by="creation asc"
	)


def _item_warehouse(item_code, company, fallback):
	"""Return the item's default warehouse for the company, or fallback."""
	wh = frappe.db.get_value(
		"Item Default",
		{"parent": item_code, "company": company},
		"default_warehouse",
	)
	return wh or fallback


def _create_pos_invoice(order):
	"""Dispatcher: credit sales get a Sales Invoice; cash/digital get a POS Invoice.

	Sales Invoice for credit:
	  - Proper AR item, Payment Entry can reference it directly.
	  - Never included in POS Closing Entry consolidation.

	POS Invoice for paid sales:
	  - Tied to the cashier's open session.
	  - Consolidated into a Sales Invoice when the session is closed.
	"""
	is_credit = (order.payment_method or "").strip().lower() == "credit"
	if is_credit:
		return _create_sales_invoice_for_credit(order)
	return _create_pos_invoice_standard(order)


def _create_sales_invoice_for_credit(order):
	"""Create and submit a Sales Invoice for a credit-sale Pharmacy Order."""
	try:
		company = (
			frappe.defaults.get_defaults().get("company")
			or frappe.db.get_single_value("Global Defaults", "default_company")
		)
		if not company:
			frappe.log_error("No default company — cannot create Sales Invoice for credit sale", "Sales Invoice")
			return None

		receivable_account = frappe.db.get_value("Company", company, "default_receivable_account")
		income_account = (
			frappe.db.get_value("Company", company, "default_income_account")
			or frappe.db.get_value("Account", {"company": company, "account_type": "Income Account", "is_group": 0}, "name")
		)

		customer = order.customer
		if not customer or not frappe.db.exists("Customer", customer):
			customer = (
				frappe.db.get_value("Customer", {"customer_name": "Walk-in Customer"}, "name")
				or frappe.db.get_value("Customer", {}, "name")
			)
		if not customer:
			frappe.log_error(f"No customer for credit order {order.name}", "Sales Invoice")
			return None

		settings         = _get_settings()
		default_warehouse = _get_default_warehouse(company, settings)

		selling_price_list = None
		pos_profile = settings.get("default_pos_profile") or None
		if pos_profile:
			selling_price_list = frappe.db.get_value("POS Profile", pos_profile, "selling_price_list")
		if not selling_price_list:
			selling_price_list = (
				frappe.db.get_value("Price List", {"selling": 1, "enabled": 1, "name": "Standard Selling"}, "name")
				or frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name")
				or "Standard Selling"
			)
		currency = (
			frappe.db.get_value("Price List", selling_price_list, "currency")
			or frappe.db.get_value("Company", company, "default_currency")
		)

		invoice = frappe.new_doc("Sales Invoice")
		invoice.customer           = customer
		invoice.company            = company
		invoice.posting_date       = order.posting_date
		invoice.posting_time       = order.posting_time or nowtime()
		invoice.set_posting_time   = 1
		invoice.debit_to           = receivable_account
		invoice.selling_price_list = selling_price_list
		invoice.currency           = currency
		invoice.conversion_rate    = 1.0
		invoice.due_date           = order.posting_date
		invoice.remarks            = f"Pharmacy Order: {order.name} (Credit Sale)"

		subtotal = flt(0)
		for oi in order.order_items:
			wh = oi.warehouse or _item_warehouse(oi.item_code, company, default_warehouse)
			item_name = oi.item_name or frappe.db.get_value("Item", oi.item_code, "item_name") or oi.item_code
			qty    = flt(oi.qty)
			rate   = flt(oi.rate)
			amount = qty * rate
			subtotal += amount
			invoice.append("items", {
				"item_code":         oi.item_code,
				"item_name":         item_name,
				"description":       item_name,
				"qty":               qty,
				"rate":              rate,
				"price_list_rate":   rate,
				"amount":            amount,
				"base_rate":         rate,
				"base_amount":       amount,
				"net_rate":          rate,
				"net_amount":        amount,
				"conversion_factor": 1.0,
				"uom":               oi.uom or "Nos",
				"stock_uom":         oi.uom or "Nos",
				"warehouse":         wh,
				"income_account":    income_account,
				"batch_no":          oi.batch_no or None,
			})

		if flt(order.discount_amount) > 0:
			invoice.discount_amount   = flt(order.discount_amount)
			invoice.apply_discount_on = "Grand Total"

		# Let ERPNext's validate pipeline compute totals and outstanding_amount.
		# Manually hardcoding these + ignore_validate causes GL posting to overwrite
		# outstanding_amount with a recalculated (sometimes 0) value on submit.
		invoice.flags.ignore_permissions = True
		invoice.flags.ignore_mandatory   = True
		invoice.insert()
		invoice.submit()
		return invoice.name

	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Sales Invoice (credit) creation failed for {order.name}")
		return None


def _create_pos_invoice_standard(order):
	"""Create and submit a POS Invoice for a paid (cash/digital) Pharmacy Order."""
	try:
		if not frappe.db.exists("DocType", "POS Invoice"):
			return None

		company = (
			frappe.defaults.get_defaults().get("company")
			or frappe.db.get_single_value("Global Defaults", "default_company")
		)
		if not company:
			frappe.log_error("No default company — cannot create POS Invoice", "POS Invoice")
			return None

		receivable_account = frappe.db.get_value("Company", company, "default_receivable_account")
		income_account = (
			frappe.db.get_value("Company", company, "default_income_account")
			or frappe.db.get_value("Account", {"company": company, "account_type": "Income Account", "is_group": 0}, "name")
		)

		customer = order.customer
		if not customer or not frappe.db.exists("Customer", customer):
			customer = (
				frappe.db.get_value("Customer", {"customer_name": "Walk-in Customer"}, "name")
				or frappe.db.get_value("Customer", {}, "name")
			)
		if not customer:
			frappe.log_error(f"No customer for order {order.name}", "POS Invoice")
			return None

		settings          = _get_settings()
		default_warehouse = _get_default_warehouse(company, settings)

		pos_profile = None
		for lookup_user in filter(None, [getattr(order, "cashier", None), order.owner]):
			session = frappe.get_all(
				"POS Opening Entry",
				filters={"user": lookup_user, "status": "Open", "docstatus": 1},
				fields=["name", "pos_profile"],
				order_by="creation desc",
				limit=1,
			)
			if session:
				pos_profile = session[0].pos_profile
				break
		if not pos_profile:
			pos_profile = settings.get("default_pos_profile") or None

		selling_price_list = None
		if pos_profile:
			selling_price_list = frappe.db.get_value("POS Profile", pos_profile, "selling_price_list")
		if not selling_price_list:
			selling_price_list = (
				frappe.db.get_value("Price List", {"selling": 1, "enabled": 1, "name": "Standard Selling"}, "name")
				or frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name")
				or "Standard Selling"
			)
		price_list_currency = (
			frappe.db.get_value("Price List", selling_price_list, "currency")
			or frappe.db.get_value("Company", company, "default_currency")
		)

		invoice = frappe.new_doc("POS Invoice")
		invoice.customer              = customer
		invoice.company               = company
		invoice.posting_date          = order.posting_date
		invoice.posting_time          = order.posting_time or nowtime()
		invoice.set_posting_time      = 1
		invoice.is_pos                = 1
		invoice.debit_to              = receivable_account
		invoice.selling_price_list    = selling_price_list
		invoice.price_list_currency   = price_list_currency
		invoice.conversion_rate       = 1.0
		invoice.plc_conversion_rate   = 1.0
		invoice.remarks               = f"Pharmacy Order: {order.name}"
		if pos_profile:
			invoice.pos_profile = pos_profile

		subtotal = flt(0)
		for oi in order.order_items:
			wh = oi.warehouse or _item_warehouse(oi.item_code, company, default_warehouse)
			item_name = oi.item_name or frappe.db.get_value("Item", oi.item_code, "item_name") or oi.item_code
			qty      = flt(oi.qty)
			rate     = flt(oi.rate)
			amount   = qty * rate
			batch_no = (oi.batch_no or "").strip() or None
			subtotal += amount
			item_row = {
				"item_code":          oi.item_code,
				"item_name":          item_name,
				"description":        item_name,
				"qty":                qty,
				"stock_qty":          qty,   # conversion_factor is 1.0; on_submit needs this for SerialBatchBundle qty
				"rate":               rate,
				"price_list_rate":    rate,
				"amount":             amount,
				"base_rate":          rate,
				"base_amount":        amount,
				"net_rate":           rate,
				"net_amount":         amount,
				"base_net_rate":      rate,
				"base_net_amount":    amount,
				"conversion_factor":  1.0,
				"uom":                oi.uom or "Nos",
				"stock_uom":          oi.uom or "Nos",
				"warehouse":          wh,
				"income_account":     income_account,
				"batch_no":           batch_no,
			}
			# ignore_validate skips validate() which normally sets stock_qty and
			# use_serial_batch_fields.  stock_qty is set above; use_serial_batch_fields
			# is set here so on_submit's make_bundle_using_old_serial_batch_fields()
			# creates the SerialBatchBundle with the correct qty and links it back to
			# this item row.  Without that link the POS closing merge log cannot copy
			# the bundle to the consolidated Sales Invoice and SLEs are created without
			# batch_no.
			if batch_no:
				item_row["use_serial_batch_fields"] = 1
			invoice.append("items", item_row)

		grand_total = flt(order.grand_total) or max(0, subtotal - flt(order.discount_amount))
		if flt(order.discount_amount) > 0:
			invoice.discount_amount   = flt(order.discount_amount)
			invoice.apply_discount_on = "Grand Total"

		invoice.total              = subtotal
		invoice.net_total          = subtotal
		invoice.base_total         = subtotal
		invoice.base_net_total     = subtotal
		invoice.grand_total        = grand_total
		invoice.base_grand_total   = grand_total
		invoice.rounded_total      = grand_total
		invoice.base_rounded_total = grand_total
		invoice.paid_amount        = grand_total
		invoice.outstanding_amount = 0

		payment_account = _get_payment_account(order.payment_method, company)
		if order.payment_method:
			row = {
				"mode_of_payment": order.payment_method,
				"amount":          grand_total,
				"default":         1,
			}
			if payment_account:
				row["account"] = payment_account
			invoice.append("payments", row)

		# POS Invoice stock deduction happens via the consolidated Sales Invoice created
		# at POS Closing time (pos_invoice_merge_log sets update_stock=1 on the Sales Invoice).
		# POS Invoice's own on_submit never calls update_stock_ledger(), so this flag
		# has no effect here and is intentionally omitted.
		invoice.flags.ignore_permissions = True
		invoice.flags.ignore_mandatory   = True
		invoice.flags.ignore_validate    = True
		invoice.insert()
		invoice.submit()
		return invoice.name

	except Exception:
		frappe.log_error(frappe.get_traceback(), f"POS Invoice creation failed for {order.name}")
		return None


def _get_payment_account(payment_method, company):
	"""Return the GL account for a payment method."""
	mode = frappe.db.get_value(
		"Mode of Payment", {"mode_of_payment": payment_method}, "name"
	) or frappe.db.get_value(
		"Mode of Payment", {"name": payment_method}, "name"
	)
	if mode:
		acc = frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": mode, "company": company},
			"default_account",
		)
		if acc:
			return acc
	# Fallback to cash account
	return frappe.db.get_value("Company", company, "default_cash_account") or \
	       frappe.db.get_value(
	           "Account",
	           {"company": company, "account_type": "Cash", "is_group": 0},
	           "name",
	       )
