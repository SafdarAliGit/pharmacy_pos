"""
Cash / Pharmacy Shift API.

Pharmacy Shift is a 1:1 operational wrapper around POS Opening/Closing
Entry (ERPNext's accounting record). All opens/closes are driven from
pharmacy_pos.pharmacy_pos.api.pos — the shift lifecycle piggybacks on
the POS session lifecycle via _create_shift_for_opening and
_close_shift_for_opening.

The helpers here keep backward-compatible endpoints alive for the
/pharmacy/cash UI that still calls get_active_shift / open_shift /
close_shift, but internally they now go through pos.py.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, today, now_datetime


def _resolve_default_pos_profile(user=None):
	"""Pick the POS Profile to auto-use when the legacy open_shift(opening_cash)
	API is called without a pos_profile argument.

	Priority:
	1. The POS Profile set on this user's "POS Profile User" assignment (if unique).
	2. If only one non-disabled POS Profile exists company-wide, use it.
	3. Else error with a helpful message.
	"""
	user = user or frappe.session.user
	rows = frappe.get_all(
		"POS Profile User",
		filters={"user": user},
		fields=["parent"],
	)
	if len(rows) == 1 and rows[0].parent:
		return rows[0].parent
	if len(rows) > 1:
		frappe.throw(_(
			"You are assigned to multiple POS Profiles. Open the session from "
			"POS Session so you can choose."
		))
	profiles = frappe.get_all(
		"POS Profile",
		filters={"disabled": 0},
		fields=["name"],
		limit=2,
	)
	if len(profiles) == 1:
		return profiles[0].name
	if not profiles:
		frappe.throw(_("No POS Profile is configured. Create one first."))
	frappe.throw(_(
		"Multiple POS Profiles exist. Open the session from POS Session "
		"so you can choose the right one."
	))


_SHIFT_HEADER_FIELDS = [
	"name", "opening_time", "opening_cash",
	"total_sales", "total_orders", "total_cash_sales",
	"expected_closing_cash", "pos_opening_entry",
	"is_legacy", "shift_type",
]


def _load_shift_employees(shift_name):
	rows = frappe.get_all(
		"Pharmacy Shift Employee",
		filters={"parent": shift_name},
		fields=[
			"name", "employee", "employee_name", "role_in_shift",
			"joined_at", "left_at", "working_hours",
			"hourly_rate", "labor_cost",
		],
		order_by="idx asc",
	)
	for r in rows:
		r["joined_at"] = str(r.get("joined_at") or "")
		r["left_at"]   = str(r.get("left_at") or "")
	return rows


@frappe.whitelist()
def get_active_shift():
	"""Return the current user's open Pharmacy Shift, if any."""
	name = frappe.db.get_value(
		"Pharmacy Shift",
		{"cashier": frappe.session.user, "shift_status": "Open"},
		"name",
	)
	if not name:
		return {"has_shift": False, "shift": None}

	shift = frappe.db.get_value(
		"Pharmacy Shift", name, _SHIFT_HEADER_FIELDS, as_dict=True,
	)

	# Refresh running totals from live POS Invoices when linked.
	if shift.get("pos_opening_entry"):
		_refresh_running_totals(name)
		shift = frappe.db.get_value(
			"Pharmacy Shift", name, _SHIFT_HEADER_FIELDS, as_dict=True,
		)

	shift["employees"] = _load_shift_employees(name)
	return {"has_shift": True, "shift": shift}


@frappe.whitelist()
def open_shift(opening_cash=0, pos_profile=None, employee_ids=None, shift_type=None):
	"""Open a new shift.

	Backward-compatible wrapper: delegates to pos.open_pos_session which
	creates the POS Opening Entry + the linked Pharmacy Shift atomically.
	`opening_cash` is applied to the Cash mode-of-payment opening balance.
	Other MOPs default to 0 (cashier can adjust later from /pharmacy/pos-session).

	`employee_ids` is a JSON array / list of Pharmacy Employee names who are
	working this shift. `shift_type` names the Pharmacy Shift Type used so
	working hours can be compared against scheduled timings on close.
	"""
	existing = frappe.db.get_value(
		"Pharmacy Shift",
		{"cashier": frappe.session.user, "shift_status": "Open"},
		"name",
	)
	if existing:
		frappe.throw(_(f"You already have an open shift: {existing}"))

	profile = pos_profile or _resolve_default_pos_profile()

	from pharmacy_pos.pharmacy_pos.api.pos import open_pos_session
	import json
	result = open_pos_session(
		pos_profile=profile,
		opening_amounts=json.dumps({"Cash": flt(opening_cash)}),
		employee_ids=employee_ids,
		shift_type=shift_type,
	)

	shift_name = result.get("shift")
	if not shift_name:
		# Fallback: the session opened but the shift didn't — find it anyway
		shift_name = frappe.db.get_value(
			"Pharmacy Shift",
			{"pos_opening_entry": result["opening_entry"]},
			"name",
		)

	return {
		"name":             shift_name,
		"opening_entry":    result.get("opening_entry"),
		"opening_time":     str(now_datetime()),
	}


@frappe.whitelist()
def close_shift(actual_closing_cash=0, notes=""):
	"""Close the current user's open shift via the unified POS flow."""
	shift_name = frappe.db.get_value(
		"Pharmacy Shift",
		{"cashier": frappe.session.user, "shift_status": "Open"},
		"name",
	)
	if not shift_name:
		frappe.throw(_("No open shift found"))

	shift = frappe.get_doc("Pharmacy Shift", shift_name)

	# Legacy shift (no linked POS Opening Entry): close in place, no
	# accounting side-effects. Kept to avoid breaking in-flight legacy
	# shifts that a user opened before the unification deploy.
	if not shift.pos_opening_entry:
		_refresh_running_totals(shift.name)
		shift.reload()
		shift.actual_closing_cash = flt(actual_closing_cash)
		shift.closing_cash_counted = flt(actual_closing_cash)
		shift.cash_variance = flt(actual_closing_cash) - flt(shift.expected_closing_cash)
		shift.closing_time = now_datetime()
		shift.shift_status = "Closed"
		if notes:
			shift.notes = (shift.notes + "\n" + notes).strip() if shift.notes else notes
		shift.flags.ignore_permissions = True
		shift.save()
		frappe.db.commit()
		return {"name": shift.name, "cash_variance": flt(shift.cash_variance)}

	# Unified path: close the POS Opening Entry → close_pos_session takes
	# care of the Pharmacy Shift via _close_shift_for_opening.
	from pharmacy_pos.pharmacy_pos.api.pos import close_pos_session
	import json
	close_pos_session(
		opening_entry=shift.pos_opening_entry,
		closing_amounts=json.dumps({"Cash": flt(actual_closing_cash)}),
	)

	if notes:
		shift.reload()
		shift.notes = (shift.notes + "\n" + notes).strip() if shift.notes else notes
		shift.flags.ignore_permissions = True
		shift.save()
		frappe.db.commit()

	shift.reload()
	return {"name": shift.name, "cash_variance": flt(shift.cash_variance)}


@frappe.whitelist()
def get_shift_summary(shift_name):
	"""Get detailed summary for a specific shift."""
	shift = frappe.get_doc("Pharmacy Shift", shift_name)
	date = str(shift.opening_time)[:10]

	breakdown = frappe.db.sql(
		"""SELECT payment_method, COUNT(*) AS order_count,
		       COALESCE(SUM(grand_total), 0) AS total_amount
		FROM `tabPharmacy Order`
		WHERE cashier = %(cashier)s AND posting_date = %(date)s
		  AND workflow_state = 'Complete' AND docstatus < 2
		GROUP BY payment_method
		ORDER BY total_amount DESC""",
		{"cashier": shift.cashier, "date": date},
		as_dict=True,
	)

	return {
		"shift": {
			"name": shift.name,
			"cashier": shift.cashier,
			"cashier_name": shift.cashier_name or shift.cashier,
			"shift_status": shift.shift_status,
			"shift_type": shift.get("shift_type") or "",
			"opening_time": str(shift.opening_time or ""),
			"closing_time": str(shift.closing_time or ""),
			"opening_cash": flt(shift.opening_cash),
			"total_sales": flt(shift.total_sales),
			"total_cash_sales": flt(shift.total_cash_sales),
			"total_orders": cint(shift.total_orders),
			"expected_closing_cash": flt(shift.expected_closing_cash),
			"actual_closing_cash": flt(shift.actual_closing_cash),
			"cash_variance": flt(shift.cash_variance),
			"total_labor_cost": flt(shift.get("total_labor_cost") or 0),
			"notes": shift.notes or "",
			"pos_opening_entry": shift.pos_opening_entry or "",
			"pos_closing_entry": shift.pos_closing_entry or "",
			"is_legacy": cint(shift.is_legacy or 0),
			"blind_close_used": cint(shift.blind_close_used or 0),
		},
		"employees": _load_shift_employees(shift_name),
		"payment_breakdown": breakdown,
	}


@frappe.whitelist()
def get_shifts(page=1, page_size=20, cashier="", from_date="", to_date="", status=""):
	"""List all shifts with optional filters."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conds = []
	vals = {}
	if cashier:
		conds.append("cashier = %(cashier)s")
		vals["cashier"] = cashier
	if status:
		conds.append("shift_status = %(status)s")
		vals["status"] = status
	if from_date:
		conds.append("DATE(opening_time) >= %(from_date)s")
		vals["from_date"] = from_date
	if to_date:
		conds.append("DATE(opening_time) <= %(to_date)s")
		vals["to_date"] = to_date

	where = ("WHERE " + " AND ".join(conds)) if conds else ""

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Shift` {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""SELECT name, cashier, cashier_name, shift_status,
		       opening_time, closing_time, opening_cash,
		       total_sales, total_orders, actual_closing_cash, cash_variance,
		       pos_opening_entry, pos_closing_entry, is_legacy
		FROM `tabPharmacy Shift` {where}
		ORDER BY opening_time DESC
		LIMIT %(lim)s OFFSET %(off)s""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"shifts": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_daily_cash_summary(date=None):
	"""Daily payment summary aggregated from completed orders."""
	date = date or today()

	summary = frappe.db.sql(
		"""SELECT COUNT(*) AS order_count,
		       COALESCE(SUM(grand_total), 0) AS total_sales,
		       COALESCE(AVG(grand_total), 0) AS avg_order_value
		FROM `tabPharmacy Order`
		WHERE posting_date = %(date)s AND workflow_state = 'Complete' AND docstatus < 2""",
		{"date": date},
		as_dict=True,
	)[0] or {}

	breakdown = frappe.db.sql(
		"""SELECT payment_method, COUNT(*) AS count,
		       COALESCE(SUM(grand_total), 0) AS amount
		FROM `tabPharmacy Order`
		WHERE posting_date = %(date)s AND workflow_state = 'Complete' AND docstatus < 2
		GROUP BY payment_method
		ORDER BY amount DESC""",
		{"date": date},
		as_dict=True,
	)

	return {
		"date": date,
		"order_count": cint(summary.get("order_count", 0)),
		"total_sales": flt(summary.get("total_sales", 0)),
		"avg_order_value": flt(summary.get("avg_order_value", 0)),
		"payment_breakdown": breakdown,
	}


def _refresh_running_totals(shift_name):
	"""Recompute total_sales / total_cash_sales / total_orders /
	expected_closing_cash from live POS Invoices tied to this shift's
	POS Opening Entry. Used to keep the active-shift widget accurate
	without waiting for close.
	"""
	shift = frappe.get_doc("Pharmacy Shift", shift_name)
	if not shift.pos_opening_entry:
		_refresh_running_totals_legacy(shift)
		return

	entry = frappe.get_doc("POS Opening Entry", shift.pos_opening_entry)

	invoice_count = cint(frappe.db.sql(
		"""SELECT COUNT(DISTINCT name) FROM `tabPOS Invoice`
		   WHERE pos_profile = %(pos_profile)s
		     AND docstatus = 1 AND owner = %(user)s
		     AND TIMESTAMP(posting_date, posting_time) >= %(start)s""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
	)[0][0])

	sales_total = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(grand_total), 0) FROM `tabPOS Invoice`
		   WHERE pos_profile = %(pos_profile)s
		     AND docstatus = 1 AND owner = %(user)s
		     AND TIMESTAMP(posting_date, posting_time) >= %(start)s""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
	)[0][0])

	cash_total = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(p.amount), 0)
		   FROM `tabSales Invoice Payment` p
		   INNER JOIN `tabPOS Invoice` inv ON inv.name = p.parent
		   WHERE inv.pos_profile = %(pos_profile)s
		     AND inv.docstatus = 1 AND inv.owner = %(user)s
		     AND TIMESTAMP(inv.posting_date, inv.posting_time) >= %(start)s
		     AND LOWER(p.mode_of_payment) = 'cash'""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
	)[0][0])

	# Compute expected_closing_cash via the canonical formula (shift_ops) so
	# drops / pickups / cash expenses / cash drawings are always subtracted.
	from pharmacy_pos.pharmacy_pos.api.shift_ops import _compute_expected_cash
	shift.opening_cash     = flt(shift.opening_cash)
	shift.total_cash_sales = cash_total
	expected = _compute_expected_cash(shift)

	frappe.db.set_value("Pharmacy Shift", shift_name, {
		"total_orders":          invoice_count,
		"total_sales":           sales_total,
		"total_cash_sales":      cash_total,
		"expected_closing_cash": expected,
	}, update_modified=False)


def _refresh_running_totals_legacy(shift):
	"""Fallback for legacy shifts (no POS Opening Entry). Uses the old
	Pharmacy Order source so the shift page still shows live numbers.
	"""
	date = str(shift.opening_time)[:10]
	row = frappe.db.sql(
		"""SELECT COUNT(*) AS cnt,
		       COALESCE(SUM(grand_total), 0) AS total,
		       COALESCE(SUM(CASE WHEN payment_method = 'Cash' THEN grand_total ELSE 0 END), 0) AS cash_total
		FROM `tabPharmacy Order`
		WHERE cashier = %(cashier)s AND posting_date = %(date)s
		  AND workflow_state = 'Complete' AND docstatus < 2""",
		{"cashier": shift.cashier, "date": date},
		as_dict=True,
	)[0] or {}

	from pharmacy_pos.pharmacy_pos.api.shift_ops import _compute_expected_cash
	shift.opening_cash     = flt(shift.opening_cash)
	shift.total_cash_sales = flt(row.get("cash_total", 0))
	expected = _compute_expected_cash(shift)

	frappe.db.set_value("Pharmacy Shift", shift.name, {
		"total_orders":          cint(row.get("cnt", 0)),
		"total_sales":           flt(row.get("total", 0)),
		"total_cash_sales":      flt(row.get("cash_total", 0)),
		"expected_closing_cash": expected,
	}, update_modified=False)


# Kept for backward compat with any external callers.
def _update_shift_totals(shift):
	_refresh_running_totals(shift.name)
	shift.reload()
