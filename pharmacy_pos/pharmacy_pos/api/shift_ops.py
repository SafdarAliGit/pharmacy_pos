"""
Mid-shift operations: cash drops, cash pickups, no-sales.

Design per Phase 2:
  - Every drop/pickup creates a submitted Journal Entry that moves cash
    from the till account (resolved from the POS Profile's Cash MOP
    account) to either Cash Safe (drop) or a pickup destination (pickup).
  - Every op gets a row in `Pharmacy Shift.transactions` (child table
    `Pharmacy Shift Transaction`) with its JE link, timestamp, performer,
    and reason.
  - No-sales do not post JEs and don't move cash. They just log an event
    that requires supervisor PIN approval (Phase 3).
  - `expected_closing_cash` on the parent Pharmacy Shift is recomputed on
    every op so the close-time variance math stays correct:
        expected = opening_cash + cash_sales
                   − drops − pickups
                   − cash expenses − cash drawings
    The last two terms come from shift-tied `Pharmacy Expense` rows with
    mode_of_payment resolving to Cash (expenses.record_expense also calls
    `_recompute_expected_cash` after posting so the number stays live).

The supervisor PIN verification lives in `supervisor.py` (Phase 3). This
module accepts an `approved_by` user from the frontend after that
verification has passed.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime, today


# ──────────────────────────────────────────────────────────────────────
#  Account resolution
# ──────────────────────────────────────────────────────────────────────


def _get_till_account(shift_doc):
	"""Resolve the "cash till" GL account for this shift.

	The cash account for a mode of payment lives on `Mode of Payment Account`
	(a child of `Mode of Payment`), keyed by company — not on the POS Profile's
	`payments` child rows. We resolve it in this order:

	1. Mode of Payment Account for "Cash" matching the POS Opening Entry's company.
	2. Pharmacy Payment Mode Account on Pharmacy Settings (if configured).
	3. Mode of Payment Account for "Cash" matching the default company.
	4. Error with an actionable message.
	"""
	# Figure out the relevant company
	company = ""
	if shift_doc.pos_opening_entry:
		company = frappe.db.get_value(
			"POS Opening Entry", shift_doc.pos_opening_entry, "company"
		) or ""
	if not company:
		company = frappe.db.get_single_value("Global Defaults", "default_company") or ""

	# 1. Mode of Payment Account for Cash on this company
	if company:
		acc = frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": "Cash", "company": company},
			"default_account",
		)
		if acc:
			return acc, company

	# 2. Pharmacy Payment Mode Account on Pharmacy Settings
	try:
		s = frappe.get_single("Pharmacy Settings")
		for row in (getattr(s, "payment_mode_accounts", []) or []):
			if (row.mode_of_payment or "").strip().lower() == "cash" and row.account:
				# Pull company from that account
				acc_company = frappe.db.get_value("Account", row.account, "company") or company
				return row.account, acc_company
	except Exception:
		pass

	# 3. Fallback: any Mode of Payment Account for Cash
	acc = frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": "Cash"},
		["default_account", "company"],
		as_dict=True,
	)
	if acc and acc.get("default_account"):
		return acc["default_account"], acc.get("company") or company

	frappe.throw(_(
		"Cannot resolve the Cash till GL account. Open Mode of Payment → Cash "
		"in ERPNext Desk and set the Default Account for your company, or map "
		"it in Pharmacy Settings → Payment Mode Accounts."
	))


def _get_cash_safe_account():
	s = frappe.get_single("Pharmacy Settings")
	acc = getattr(s, "cash_safe_account", "") or ""
	if not acc:
		frappe.throw(_(
			"Cash Safe Account is not set. Pharmacy Settings → Cash Management → "
			"Cash Safe Account."
		))
	return acc


def _resolve_pickup_destination(label):
	s = frappe.get_single("Pharmacy Settings")
	for row in (s.pickup_destinations or []):
		if (row.label or "").strip().lower() == (label or "").strip().lower():
			return row.account
	frappe.throw(_(
		f"Pickup destination '{label}' is not configured. Pharmacy Settings → "
		"Cash Management → Cash Pickup Destinations."
	))


def _get_approval_thresholds():
	s = frappe.get_single("Pharmacy Settings")
	return {
		"drop":   flt(getattr(s, "cash_drop_approval_threshold", 0) or 0),
		"pickup": flt(getattr(s, "cash_pickup_approval_threshold", 0) or 0),
	}


# ──────────────────────────────────────────────────────────────────────
#  Current-user helpers
# ──────────────────────────────────────────────────────────────────────


def _get_open_shift_doc():
	name = frappe.db.get_value(
		"Pharmacy Shift",
		{"cashier": frappe.session.user, "shift_status": "Open"},
		"name",
	)
	if not name:
		frappe.throw(_("No open shift for the current user."))
	return frappe.get_doc("Pharmacy Shift", name)


# ──────────────────────────────────────────────────────────────────────
#  Journal Entry posting
# ──────────────────────────────────────────────────────────────────────


def _post_cash_movement(company, from_account, to_account, amount, remark, cheque_no=None):
	"""Submit a 2-leg Journal Entry: Debit `to_account`, Credit `from_account`."""
	je = frappe.new_doc("Journal Entry")
	je.voucher_type  = "Cash Entry"
	je.posting_date  = today()
	je.company       = company
	je.user_remark   = remark[:140] if remark else ""
	je.append("accounts", {
		"account":      from_account,
		"credit_in_account_currency": flt(amount),
		"debit_in_account_currency":  0,
	})
	je.append("accounts", {
		"account":      to_account,
		"debit_in_account_currency":  flt(amount),
		"credit_in_account_currency": 0,
	})
	je.flags.ignore_permissions = True
	je.insert()
	je.submit()
	return je.name


# ──────────────────────────────────────────────────────────────────────
#  Expected-cash recomputation (keeps Pharmacy Shift in sync)
# ──────────────────────────────────────────────────────────────────────


def _cash_outflows_from_expenses(shift_name):
	"""Sum of shift-tied, Posted cash expenses + drawings.

	Any Pharmacy Expense (Expense or Drawing) that was recorded against this
	shift and paid from Cash reduces the till's expected closing balance.
	Cancelled / Pending rows are excluded.
	"""
	if not shift_name:
		return 0.0
	val = frappe.db.sql(
		"""SELECT COALESCE(SUM(amount), 0)
		   FROM `tabPharmacy Expense`
		   WHERE shift = %s
		     AND status = 'Posted'
		     AND LOWER(COALESCE(mode_of_payment, '')) = 'cash'""",
		(shift_name,),
	)[0][0]
	return flt(val)


def _sum_drops_pickups(shift_doc):
	total = 0.0
	for t in (shift_doc.transactions or []):
		if t.transaction_type in ("Cash Drop", "Cash Pickup") \
				and (t.status or "") in ("Posted", "Pending"):
			total += flt(t.amount)
	return total


def _compute_expected_cash(shift_doc):
	"""Canonical expected-closing-cash formula for a Pharmacy Shift.

	    expected = opening_cash
	             + total_cash_sales
	             − drops − pickups
	             − cash expenses − cash drawings

	Uses the live `opening_cash` / `total_cash_sales` on the passed doc so
	callers can set those first (e.g. inside _refresh_running_totals or
	close_pos_session) without an extra DB round-trip.
	"""
	return (
		flt(shift_doc.opening_cash)
		+ flt(shift_doc.total_cash_sales)
		- _sum_drops_pickups(shift_doc)
		- _cash_outflows_from_expenses(shift_doc.name)
	)


def _recompute_expected_cash(shift_doc):
	"""Refresh running sales totals, then persist the canonical expected
	closing cash. Returns the new value.
	"""
	from pharmacy_pos.pharmacy_pos.api.cash import _refresh_running_totals
	_refresh_running_totals(shift_doc.name)
	shift_doc.reload()

	expected = _compute_expected_cash(shift_doc)
	frappe.db.set_value("Pharmacy Shift", shift_doc.name,
	                    "expected_closing_cash", expected,
	                    update_modified=False)
	return expected


# ──────────────────────────────────────────────────────────────────────
#  Public API — cash drop, cash pickup, no-sale
# ──────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def add_cash_drop(amount, reason="", approver_user=None, approver_pin=None):
	"""Move cash from the POS till to the pharmacy's Cash Safe account.

	If the amount exceeds `cash_drop_approval_threshold`, the caller must
	pass a valid (approver_user, approver_pin) pair — verified here against
	the supervisor PIN on that User.
	"""
	amount = flt(amount)
	if amount <= 0:
		frappe.throw(_("Drop amount must be greater than zero."))

	shift = _get_open_shift_doc()
	till_account, company = _get_till_account(shift)
	safe_account = _get_cash_safe_account()

	# Approval gate — above threshold requires supervisor
	thresholds = _get_approval_thresholds()
	approved_by = None
	if amount > thresholds["drop"] > 0:
		if not approver_user or not approver_pin:
			frappe.throw(_(
				f"Drops over {thresholds['drop']:.2f} require supervisor PIN approval."
			))
		from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
		verify_supervisor_pin(
			approver=approver_user,
			pin=approver_pin,
			action="Cash Drop Over Limit",
			shift=shift.name,
			context_amount=amount,
			notes=f"drop reason: {reason or '—'}",
		)
		approved_by = approver_user

	remark = f"Cash drop from shift {shift.name} by {frappe.session.user}. Reason: {reason or '—'}"
	je_name = None
	status  = "Posted"
	try:
		je_name = _post_cash_movement(
			company=company,
			from_account=till_account,
			to_account=safe_account,
			amount=amount,
			remark=remark,
		)
	except Exception as exc:
		frappe.db.rollback()
		frappe.log_error(title="Cash drop JE failed", message=str(exc))
		frappe.throw(_(f"Failed to post Journal Entry: {exc}"))

	shift.reload()
	shift.append("transactions", {
		"transaction_type":    "Cash Drop",
		"transaction_time":    now_datetime(),
		"amount":              amount,
		"mode_of_payment":     "Cash",
		"destination_account": safe_account,
		"reason":              reason,
		"performed_by":        frappe.session.user,
		"approved_by":         approved_by or None,
		"journal_entry":       je_name,
		"status":              status,
	})
	shift.flags.ignore_permissions = True
	shift.save()

	_recompute_expected_cash(shift)
	frappe.db.commit()

	return {
		"ok": True,
		"shift": shift.name,
		"journal_entry": je_name,
		"expected_closing_cash": flt(frappe.db.get_value(
			"Pharmacy Shift", shift.name, "expected_closing_cash"
		)),
	}


@frappe.whitelist()
def add_cash_pickup(amount, destination_label, reason="", approver_user=None, approver_pin=None):
	"""Move cash from the POS till to a configured pickup destination.

	Above `cash_pickup_approval_threshold`, supervisor PIN is required.
	"""
	amount = flt(amount)
	if amount <= 0:
		frappe.throw(_("Pickup amount must be greater than zero."))
	if not destination_label:
		frappe.throw(_("Destination is required for a pickup."))

	shift = _get_open_shift_doc()
	till_account, company = _get_till_account(shift)
	dest_account = _resolve_pickup_destination(destination_label)

	thresholds = _get_approval_thresholds()
	approved_by = None
	if amount > thresholds["pickup"] > 0:
		if not approver_user or not approver_pin:
			frappe.throw(_(
				f"Pickups over {thresholds['pickup']:.2f} require supervisor PIN approval."
			))
		from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
		verify_supervisor_pin(
			approver=approver_user,
			pin=approver_pin,
			action="Cash Pickup Over Limit",
			shift=shift.name,
			context_amount=amount,
			notes=f"pickup destination: {destination_label}; reason: {reason or '—'}",
		)
		approved_by = approver_user

	remark = (f"Cash pickup from shift {shift.name} by {frappe.session.user}. "
	          f"Destination: {destination_label}. Reason: {reason or '—'}")
	je_name = None
	try:
		je_name = _post_cash_movement(
			company=company,
			from_account=till_account,
			to_account=dest_account,
			amount=amount,
			remark=remark,
		)
	except Exception as exc:
		frappe.db.rollback()
		frappe.log_error(title="Cash pickup JE failed", message=str(exc))
		frappe.throw(_(f"Failed to post Journal Entry: {exc}"))

	shift.reload()
	shift.append("transactions", {
		"transaction_type":    "Cash Pickup",
		"transaction_time":    now_datetime(),
		"amount":              amount,
		"mode_of_payment":     "Cash",
		"destination_account": dest_account,
		"reason":              f"[{destination_label}] {reason or ''}".strip(),
		"performed_by":        frappe.session.user,
		"approved_by":         approved_by or None,
		"journal_entry":       je_name,
		"status":              "Posted",
	})
	shift.flags.ignore_permissions = True
	shift.save()

	_recompute_expected_cash(shift)
	frappe.db.commit()

	return {
		"ok": True,
		"shift": shift.name,
		"journal_entry": je_name,
		"expected_closing_cash": flt(frappe.db.get_value(
			"Pharmacy Shift", shift.name, "expected_closing_cash"
		)),
	}


@frappe.whitelist()
def record_no_sale(reason="", approver_user=None, approver_pin=None):
	"""Log a drawer-open-without-sale event. Always requires supervisor PIN."""
	if not (reason or "").strip():
		frappe.throw(_("Reason is required for a no-sale."))
	if not approver_user or not approver_pin:
		frappe.throw(_("No-sale requires supervisor PIN approval."))

	shift = _get_open_shift_doc()

	from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
	verify_supervisor_pin(
		approver=approver_user,
		pin=approver_pin,
		action="No Sale",
		shift=shift.name,
		context_amount=0,
		notes=f"no-sale reason: {reason}",
	)

	shift.reload()
	shift.append("transactions", {
		"transaction_type":    "No Sale",
		"transaction_time":    now_datetime(),
		"amount":              0,
		"mode_of_payment":     "Cash",
		"reason":              reason,
		"performed_by":        frappe.session.user,
		"approved_by":         approver_user,
		"status":              "Posted",
	})
	shift.flags.ignore_permissions = True
	shift.save()
	frappe.db.commit()
	return {"ok": True, "shift": shift.name}


# ──────────────────────────────────────────────────────────────────────
#  Public API — read helpers for the frontend
# ──────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def get_shift_transactions(shift_name=None):
	"""List transactions for a shift (current user's open shift by default)."""
	if not shift_name:
		shift_name = frappe.db.get_value(
			"Pharmacy Shift",
			{"cashier": frappe.session.user, "shift_status": "Open"},
			"name",
		)
	if not shift_name:
		return {"shift": None, "transactions": []}

	rows = frappe.db.sql(
		"""SELECT name, transaction_type, transaction_time, amount,
		          mode_of_payment, destination_account, reason,
		          performed_by, approved_by, journal_entry, status
		   FROM `tabPharmacy Shift Transaction`
		   WHERE parent = %(p)s
		   ORDER BY transaction_time DESC""",
		{"p": shift_name},
		as_dict=True,
	)
	for r in rows:
		r["transaction_time"] = str(r["transaction_time"]) if r.get("transaction_time") else ""
	return {"shift": shift_name, "transactions": rows}


@frappe.whitelist()
def get_pickup_destinations():
	"""Labels available in the pickup modal dropdown."""
	s = frappe.get_single("Pharmacy Settings")
	return [
		{"label": r.label, "account": r.account}
		for r in (s.pickup_destinations or []) if r.label and r.account
	]


@frappe.whitelist()
def get_cash_ops_config():
	"""Thresholds + whether drop/pickup are configured (for UI gating)."""
	s = frappe.get_single("Pharmacy Settings")
	return {
		"cash_safe_account_set": bool(getattr(s, "cash_safe_account", "")),
		"has_pickup_destinations": bool(s.pickup_destinations or []),
		"drop_threshold":   flt(getattr(s, "cash_drop_approval_threshold", 0) or 0),
		"pickup_threshold": flt(getattr(s, "cash_pickup_approval_threshold", 0) or 0),
	}


# ──────────────────────────────────────────────────────────────────────
#  Shift Team (Pharmacy Shift Employee rows) — add / checkout / update
#
#  All operate on the current user's open shift. Managers can also pass
#  `shift_name` explicitly to operate on someone else's shift.
# ──────────────────────────────────────────────────────────────────────


def _resolve_shift(shift_name=None):
	if shift_name:
		return frappe.get_doc("Pharmacy Shift", shift_name)
	return _get_open_shift_doc()


@frappe.whitelist()
def add_employees_to_shift(employee_ids, shift_name=None):
	"""Append one or more Pharmacy Employees to a shift's team mid-shift.

	Rows with the same employee are deduped — if a row for that employee
	already exists (and hasn't been checked out), we skip it.
	"""
	shift = _resolve_shift(shift_name)
	if (shift.shift_status or "") != "Open":
		frappe.throw(_("Employees can only be added to an open shift."))

	if isinstance(employee_ids, str):
		import json as _json
		try:
			employee_ids = _json.loads(employee_ids)
		except Exception:
			employee_ids = [e.strip() for e in employee_ids.split(",") if e.strip()]

	existing_open = {
		(row.employee) for row in (shift.employees or [])
		if not row.left_at
	}

	added = []
	for emp_id in employee_ids or []:
		if not emp_id or emp_id in existing_open:
			continue
		emp = frappe.db.get_value(
			"Pharmacy Employee", emp_id,
			["employee_name", "designation", "hourly_rate", "pay_type", "active"],
			as_dict=True,
		)
		if not emp or not cint(emp.get("active", 1)):
			continue
		shift.append("employees", {
			"employee":       emp_id,
			"employee_name":  emp.get("employee_name") or emp_id,
			"role_in_shift":  emp.get("designation") or "",
			"joined_at":      now_datetime(),
			"pay_type":       emp.get("pay_type") or "Hourly",
			"hourly_rate":    flt(emp.get("hourly_rate") or 0),
		})
		added.append(emp_id)

	shift.flags.ignore_permissions = True
	shift.save()
	frappe.db.commit()
	return {"shift": shift.name, "added": added}


@frappe.whitelist()
def checkout_shift_employee(row_name, left_at=None, shift_name=None):
	"""Mark an employee as having left mid-shift.

	Working hours and labor cost are computed immediately so the shift's
	running labor total is accurate even before close.
	"""
	shift = _resolve_shift(shift_name)
	if (shift.shift_status or "") != "Open":
		frappe.throw(_("Can only check out employees from an open shift."))

	target = None
	for row in (shift.employees or []):
		if row.name == row_name:
			target = row
			break
	if not target:
		frappe.throw(_("Team row not found on this shift."))
	if target.left_at:
		frappe.throw(_("This employee is already checked out."))

	target.left_at = left_at or now_datetime()
	_recompute_shift_team_hours(shift)

	shift.flags.ignore_permissions = True
	shift.save()
	frappe.db.commit()
	return {
		"row":          target.name,
		"left_at":      str(target.left_at),
		"working_hours": flt(target.working_hours or 0),
		"labor_cost":   flt(target.labor_cost or 0),
		"total_labor_cost": flt(shift.total_labor_cost or 0),
	}


@frappe.whitelist()
def remove_shift_employee(row_name, shift_name=None):
	"""Remove an accidentally-added employee row from an open shift."""
	shift = _resolve_shift(shift_name)
	if (shift.shift_status or "") != "Open":
		frappe.throw(_("Can only edit the team on an open shift."))

	new_rows = [r for r in (shift.employees or []) if r.name != row_name]
	if len(new_rows) == len(shift.employees or []):
		frappe.throw(_("Team row not found on this shift."))
	shift.employees = new_rows
	_recompute_shift_team_hours(shift)

	shift.flags.ignore_permissions = True
	shift.save()
	frappe.db.commit()
	return {"shift": shift.name, "removed": row_name}


@frappe.whitelist()
def update_shift_employee_times(rows, shift_name=None):
	"""Bulk update left_at (and optionally joined_at) on team rows.

	Called by the Close Shift dialog right before close_shift so the
	cashier can tweak a specific person's exit time from the summary grid.
	"""
	import json as _json
	if isinstance(rows, str):
		rows = _json.loads(rows)
	shift = _resolve_shift(shift_name)

	by_name = {r.name: r for r in (shift.employees or [])}
	for u in rows or []:
		row = by_name.get(u.get("name"))
		if not row:
			continue
		if "joined_at" in u and u["joined_at"]:
			row.joined_at = u["joined_at"]
		if "left_at" in u and u["left_at"]:
			row.left_at = u["left_at"]
		if "role_in_shift" in u:
			row.role_in_shift = (u.get("role_in_shift") or "").strip()
	_recompute_shift_team_hours(shift)

	shift.flags.ignore_permissions = True
	shift.save()
	frappe.db.commit()
	return {
		"shift": shift.name,
		"total_labor_cost": flt(shift.total_labor_cost or 0),
	}


def _recompute_shift_team_hours(shift):
	"""Internal: refresh working_hours + labor_cost on every child row."""
	from frappe.utils import get_datetime
	from pharmacy_pos.pharmacy_pos.doctype.pharmacy_employee.pharmacy_employee import compute_labor_cost
	total = 0.0
	for row in (shift.employees or []):
		hours = 0.0
		try:
			s = get_datetime(row.joined_at) if row.joined_at else None
			e = get_datetime(row.left_at)   if row.left_at else None
			if s and e and e > s:
				hours = (e - s).total_seconds() / 3600.0
		except Exception:
			hours = 0.0
		row.working_hours = round(hours, 2)
		row.labor_cost    = compute_labor_cost(hours, row.hourly_rate, row.pay_type)
		total += flt(row.labor_cost)
	shift.total_labor_cost = round(total, 2)
