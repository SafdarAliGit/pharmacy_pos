import datetime

import frappe
from frappe import _
from frappe.utils import cint, flt, today, now_datetime, nowtime


# ──────────────────────────────────────────────────────────────────────
#  Shift Window Enforcement
#
#  A POS session must be opened under a Shift Type, and the open time
#  must fall inside that shift's window (start_time - early_grace,
#  end_time + late_grace). Overnight shifts (end_time < start_time)
#  are supported as wrap-around windows. Shift types with blank
#  start/end are treated as "always valid" (flexible / on-call).
#
#  Cashiers are hard-blocked outside the window. Pharmacy Owner /
#  Pharmacy Manager / System Manager can override with a reason, which
#  is persisted on the Pharmacy Shift (is_override, override_reason,
#  override_note).
# ──────────────────────────────────────────────────────────────────────

_OVERRIDE_ROLES = ("Pharmacy Owner", "Pharmacy Manager", "System Manager")

_OVERRIDE_REASONS = (
	"Power Outage",
	"Holiday / Special Hours",
	"Staff Emergency",
	"System Issue",
	"Other",
)


def _parse_shift_time(val):
	"""Accept a stored time value (timedelta / time / str) and return a
	`datetime.time` or None when blank."""
	if val is None or val == "":
		return None
	if isinstance(val, datetime.time):
		return val
	if isinstance(val, datetime.timedelta):
		total = int(val.total_seconds()) % (24 * 3600)
		h, rem = divmod(total, 3600)
		m, s = divmod(rem, 60)
		return datetime.time(h, m, s)
	s = str(val).strip()
	if not s:
		return None
	# "HH:MM" or "HH:MM:SS"
	parts = s.split(":")
	try:
		h = int(parts[0]); m = int(parts[1]) if len(parts) > 1 else 0
		sec = int(parts[2]) if len(parts) > 2 else 0
		return datetime.time(h % 24, m, sec)
	except (ValueError, IndexError):
		return None


def _minutes_offset(now_t, start_t, end_t, early, late):
	"""Return `{in_window, offset_min, nearest_edge}`.

	`offset_min` is 0 when inside the (start - early_grace, end + late_grace)
	window, negative when before the early-grace edge, positive when past the
	late-grace edge. Handles overnight (end < start) by splitting the day.
	`nearest_edge` is 'before' or 'after' for the UI message.
	"""
	# Convert to minute-of-day
	def mod(t):
		return t.hour * 60 + t.minute

	now_m   = mod(now_t)
	start_m = mod(start_t)
	end_m   = mod(end_t)
	early   = max(0, int(early or 0))
	late    = max(0, int(late  or 0))

	# For overnight shifts, work in a 48-hour space: if end_m <= start_m,
	# end lives on "day 2". Pick whichever interpretation of `now_m`
	# (today or yesterday) lands us closest to the window.
	if end_m <= start_m:
		end_m += 24 * 60
		# Try now in both halves; keep the one yielding the smallest |offset|.
		candidates = [now_m, now_m + 24 * 60]
	else:
		candidates = [now_m]

	best = None
	for n in candidates:
		lo = start_m - early
		hi = end_m + late
		if lo <= n <= hi:
			cand = {"in_window": True, "offset_min": 0, "nearest_edge": "in"}
		elif n < lo:
			cand = {"in_window": False, "offset_min": -(lo - n), "nearest_edge": "before"}
		else:
			cand = {"in_window": False, "offset_min": (n - hi), "nearest_edge": "after"}
		if best is None or abs(cand["offset_min"]) < abs(best["offset_min"]):
			best = cand
	return best


def _check_shift_window(shift_type_name, now_dt=None):
	"""Return a status dict for a shift type against `now_dt` (server clock).

	Shape:
	  {
	    ok:              bool,        # True ⇒ safe to open now
	    has_times:       bool,        # False ⇒ shift has no schedule (always ok)
	    shift_type:      str,
	    shift_name:      str,
	    start_time:      "HH:MM:SS",
	    end_time:        "HH:MM:SS",
	    early_grace_min: int,
	    late_grace_min:  int,
	    offset_min:      int,         # signed distance from the window edge
	    nearest_edge:    'in'|'before'|'after',
	    server_now:      "YYYY-MM-DD HH:MM:SS",
	    message:         str,         # human sentence for display
	  }
	"""
	now_dt = now_dt or now_datetime()
	st = frappe.db.get_value(
		"Pharmacy Shift Type",
		shift_type_name,
		[
			"name", "shift_name", "start_time", "end_time",
			"early_grace_min", "late_grace_min", "enabled",
		],
		as_dict=True,
	)
	if not st:
		frappe.throw(_("Shift Type '{0}' not found.").format(shift_type_name))

	start_t = _parse_shift_time(st.start_time)
	end_t   = _parse_shift_time(st.end_time)

	base = {
		"shift_type":      st.name,
		"shift_name":      st.shift_name,
		"start_time":      start_t.strftime("%H:%M:%S") if start_t else "",
		"end_time":        end_t.strftime("%H:%M:%S")   if end_t   else "",
		"early_grace_min": cint(st.early_grace_min),
		"late_grace_min":  cint(st.late_grace_min),
		"server_now":      now_dt.strftime("%Y-%m-%d %H:%M:%S"),
	}

	# Blank times ⇒ flexible / always valid
	if not start_t or not end_t:
		return {
			**base,
			"ok": True, "has_times": False,
			"offset_min": 0, "nearest_edge": "in",
			"message": _("No schedule set on this shift — always valid."),
		}

	res = _minutes_offset(
		now_dt.time(), start_t, end_t,
		cint(st.early_grace_min), cint(st.late_grace_min),
	)

	if res["in_window"]:
		msg = _("Within shift window.")
	elif res["nearest_edge"] == "before":
		mins = abs(res["offset_min"])
		msg = _("Shift starts in about {0} min (current time is outside the early-grace window).").format(mins)
	else:
		mins = abs(res["offset_min"])
		msg = _("Shift ended about {0} min ago (current time is past the late-grace window).").format(mins)

	return {**base, "ok": res["in_window"], "has_times": True,
	        "offset_min": res["offset_min"], "nearest_edge": res["nearest_edge"],
	        "message": msg}


@frappe.whitelist()
def check_shift_window(shift_type):
	"""Whitelisted single-shift-window lookup. Used by the SPA for UX feedback."""
	if not shift_type:
		frappe.throw(_("shift_type is required"))
	return _check_shift_window(shift_type)


def _has_override_role():
	return bool(set(frappe.get_roles()) & set(_OVERRIDE_ROLES))


# ──────────────────────────────────────────────────────────────────────
#  Pharmacy Shift ↔ POS Session binding helpers
#
#  Every active POS Opening Entry has a 1:1 Pharmacy Shift that mirrors
#  it. The shift is the operational log (cash drops, no-sales, variance
#  approvals, notes); the POS Opening/Closing Entry is the accounting
#  record. Both lifecycles are driven atomically from open_pos_session()
#  and close_pos_session().
# ──────────────────────────────────────────────────────────────────────


def _create_shift_for_opening(opening_entry, employee_ids=None, shift_type=None,
                              override_reason=None, override_note=None):
	"""Create a Pharmacy Shift linked to a POS Opening Entry.

	Pulls cashier, opening time, and opening cash directly from the
	POS Opening Entry so there is a single source of truth.

	If `employee_ids` is a non-empty list of Pharmacy Employee names, each
	one becomes a row in the shift's `employees` child table with
	joined_at = opening_time. `shift_type` is stored on the shift so
	working hours can later be compared against the scheduled timings.

	When `override_reason` is set, the shift is marked as having been
	opened outside the Shift Type's time window (is_override = 1).
	"""
	entry = frappe.get_doc("POS Opening Entry", opening_entry) \
		if isinstance(opening_entry, str) else opening_entry

	opening_cash = 0.0
	for bd in entry.balance_details:
		if (bd.mode_of_payment or "").strip().lower() == "cash":
			opening_cash = flt(bd.opening_amount)
			break

	user       = entry.user or frappe.session.user
	full_name  = frappe.db.get_value("User", user, "full_name") or user
	opening_dt = entry.period_start_date or now_datetime()

	shift = frappe.new_doc("Pharmacy Shift")
	shift.cashier               = user
	shift.cashier_name          = full_name
	shift.shift_status          = "Open"
	shift.opening_time          = opening_dt
	shift.opening_cash          = opening_cash
	shift.total_sales           = 0
	shift.total_cash_sales      = 0
	shift.total_orders          = 0
	shift.expected_closing_cash = opening_cash
	shift.pos_opening_entry     = entry.name
	shift.is_legacy             = 0
	if shift_type:
		shift.shift_type = shift_type
	if override_reason:
		shift.is_override     = 1
		shift.override_reason = override_reason
		shift.override_note   = (override_note or "").strip() or None

	if employee_ids:
		if isinstance(employee_ids, str):
			import json as _json
			try:
				employee_ids = _json.loads(employee_ids)
			except Exception:
				employee_ids = [e.strip() for e in employee_ids.split(",") if e.strip()]
		seen = set()
		for emp_id in employee_ids:
			if not emp_id or emp_id in seen:
				continue
			seen.add(emp_id)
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
				"joined_at":      opening_dt,
				"pay_type":       emp.get("pay_type") or "Hourly",
				"hourly_rate":    flt(emp.get("hourly_rate") or 0),
			})

	shift.flags.ignore_permissions = True
	shift.insert()
	return shift.name


def _close_shift_for_opening(opening_entry, closing_entry_name, closing_amounts, notes="", blind_close=False):
	"""Close the Pharmacy Shift linked to a POS Opening Entry.

	Called from close_pos_session() right after the POS Closing Entry is
	submitted. Pulls cash sales totals from the POS Invoices on this
	session so they stay consistent with the accounting record.
	"""
	shift_name = frappe.db.get_value(
		"Pharmacy Shift",
		{"pos_opening_entry": opening_entry, "shift_status": "Open"},
		"name",
	)
	if not shift_name:
		# No linked shift — nothing to close (legacy opening or open_pos_session
		# ran before this unification was deployed). Not fatal.
		return None

	shift = frappe.get_doc("Pharmacy Shift", shift_name)

	entry = frappe.get_doc("POS Opening Entry", opening_entry)
	totals = frappe.db.sql(
		"""
		SELECT COUNT(*) AS cnt,
		       COALESCE(SUM(inv.grand_total), 0) AS total,
		       COALESCE(SUM(CASE WHEN LOWER(p.mode_of_payment) = 'cash'
		                         THEN p.amount ELSE 0 END), 0) AS cash_total
		FROM `tabPOS Invoice` inv
		LEFT JOIN `tabSales Invoice Payment` p ON p.parent = inv.name
		WHERE inv.pos_profile = %(pos_profile)s
		  AND inv.docstatus = 1
		  AND inv.owner = %(user)s
		  AND TIMESTAMP(inv.posting_date, inv.posting_time) >= %(start)s
		""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
		as_dict=True,
	)[0] or {}

	# Distinct invoice count (the join to payments inflates the row count)
	invoice_count = cint(frappe.db.sql(
		"""
		SELECT COUNT(DISTINCT name) FROM `tabPOS Invoice`
		WHERE pos_profile = %(pos_profile)s
		  AND docstatus = 1 AND owner = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
		""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
	)[0][0])

	sales_total = flt(frappe.db.sql(
		"""
		SELECT COALESCE(SUM(grand_total), 0) FROM `tabPOS Invoice`
		WHERE pos_profile = %(pos_profile)s
		  AND docstatus = 1 AND owner = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
		""",
		{
			"pos_profile": entry.pos_profile,
			"user": entry.user,
			"start": entry.period_start_date,
		},
	)[0][0])

	cash_sales = flt(totals.get("cash_total") or 0)

	closing_cash = 0.0
	if isinstance(closing_amounts, dict):
		for mop, amt in closing_amounts.items():
			if (mop or "").strip().lower() == "cash":
				closing_cash = flt(amt)
				break

	# Expected closing cash uses the canonical formula so drops, pickups
	# and shift-tied cash expenses / drawings all reduce the drawer.
	from pharmacy_pos.pharmacy_pos.api.shift_ops import _compute_expected_cash
	shift.total_cash_sales = cash_sales
	expected = _compute_expected_cash(shift)
	closing_dt = now_datetime()

	shift.total_orders          = invoice_count
	shift.total_sales           = sales_total
	shift.expected_closing_cash = expected
	shift.actual_closing_cash   = closing_cash
	shift.closing_cash_counted  = closing_cash
	shift.cash_variance         = closing_cash - expected
	shift.closing_time          = closing_dt
	shift.shift_status          = "Closed"
	shift.blind_close_used      = 1 if blind_close else 0
	if closing_entry_name:
		shift.pos_closing_entry = closing_entry_name
	if notes:
		shift.notes = (shift.notes + "\n" + notes).strip() if shift.notes else notes

	# Compute per-employee working hours + labor cost for any rows that
	# didn't already check out mid-shift.
	from pharmacy_pos.pharmacy_pos.doctype.pharmacy_employee.pharmacy_employee import compute_labor_cost
	total_labor = 0.0
	for row in (shift.employees or []):
		if not row.left_at:
			row.left_at = closing_dt
		try:
			from frappe.utils import get_datetime
			start_dt = get_datetime(row.joined_at) if row.joined_at else None
			end_dt   = get_datetime(row.left_at)   if row.left_at else None
			hours = 0.0
			if start_dt and end_dt and end_dt > start_dt:
				hours = (end_dt - start_dt).total_seconds() / 3600.0
			row.working_hours = round(hours, 2)
			row.labor_cost    = compute_labor_cost(hours, row.hourly_rate, row.pay_type)
			total_labor += flt(row.labor_cost)
		except Exception:
			row.working_hours = 0.0
			row.labor_cost    = 0.0
	shift.total_labor_cost = round(total_labor, 2)

	shift.flags.ignore_permissions = True
	shift.save()
	return shift.name


@frappe.whitelist()
def get_pos_profiles():
	"""List active POS Profiles."""
	return frappe.get_list(
		"POS Profile",
		fields=["name", "company", "warehouse"],
		filters={"disabled": 0},
		order_by="name",
	)


@frappe.whitelist()
def get_active_session():
	"""Return current user's open POS Opening Entry, or None."""
	user = frappe.session.user

	entries = frappe.get_all(
		"POS Opening Entry",
		filters={"user": user, "status": "Open", "docstatus": 1},
		fields=["name", "pos_profile", "company", "period_start_date", "posting_date"],
		order_by="creation desc",
		limit=1,
	)
	if not entries:
		return None

	entry = entries[0]

	stats = frappe.db.sql("""
		SELECT COUNT(*) AS cnt, COALESCE(SUM(grand_total), 0) AS total
		FROM `tabPOS Invoice`
		WHERE pos_profile = %(pos_profile)s
		  AND docstatus = 1
		  AND owner = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
	""", {
		"pos_profile": entry.pos_profile,
		"user": user,
		"start": entry.period_start_date,
	}, as_dict=True)

	stat = stats[0] if stats else {}

	payment_totals = frappe.db.sql("""
		SELECT p.mode_of_payment, COALESCE(SUM(p.amount), 0) AS amount
		FROM `tabSales Invoice Payment` p
		INNER JOIN `tabPOS Invoice` inv ON inv.name = p.parent
		WHERE inv.pos_profile = %(pos_profile)s
		  AND inv.docstatus = 1
		  AND inv.owner = %(user)s
		  AND TIMESTAMP(inv.posting_date, inv.posting_time) >= %(start)s
		GROUP BY p.mode_of_payment
	""", {
		"pos_profile": entry.pos_profile,
		"user": user,
		"start": entry.period_start_date,
	}, as_dict=True)

	balance_details = frappe.get_all(
		"POS Opening Entry Detail",
		filters={"parent": entry.name},
		fields=["mode_of_payment", "opening_amount"],
	)

	return {
		"opening_entry": entry.name,
		"pos_profile": entry.pos_profile,
		"company": entry.company,
		"period_start_date": str(entry.period_start_date),
		"invoice_count": cint(stat.get("cnt", 0)),
		"total_sales": flt(stat.get("total", 0)),
		"balance_details": balance_details,
		"payment_totals": payment_totals,
	}


@frappe.whitelist()
def get_profile_payments(pos_profile):
	"""Return payment methods configured on a POS Profile."""
	if not pos_profile:
		return []
	profile = frappe.get_doc("POS Profile", pos_profile)
	return [
		{
			"mode_of_payment": pm.mode_of_payment,
			"default": cint(pm.default),
			"type": frappe.db.get_value("Mode of Payment", pm.mode_of_payment, "type") or "",
		}
		for pm in profile.payments
	]


@frappe.whitelist()
def open_pos_session(pos_profile, opening_amounts=None, employee_ids=None,
                     shift_type=None, override_reason=None, override_note=None):
	"""Create and submit a POS Opening Entry for the current user.

	`shift_type` — **required**. The Pharmacy Shift Type under which this
	session is opened. The server validates that the current time falls
	inside the shift's window (start_time − early_grace, end_time + late_grace),
	with overnight wrap-around supported. Shift types with no start/end are
	treated as flexible and always valid.

	If the window check fails:
	  - Cashiers are rejected outright.
	  - Pharmacy Owner / Manager / System Manager may override by passing
	    `override_reason` (one of the fixed options). `override_note` is
	    required when `override_reason == 'Other'`.

	`employee_ids` — JSON array or Python list of Pharmacy Employee names
	to record on the linked Pharmacy Shift.
	"""
	if not pos_profile:
		frappe.throw(_("POS Profile is required"))

	# Shift Type is now mandatory.
	if not shift_type:
		frappe.throw(_("Shift Type is required to open a POS session."))

	# Enforce the time window. Blank-times shifts are treated as always valid.
	status = _check_shift_window(shift_type)
	if not status["ok"]:
		if not _has_override_role():
			frappe.throw(_(
				"This session cannot be opened under shift \"{0}\" right now — {1} "
				"Ask a manager to open it or pick the correct shift."
			).format(status["shift_name"], status["message"]))
		# Manager / Owner path — require a reason to proceed.
		if not override_reason:
			# Specific prefix so the SPA can detect this and show the modal.
			frappe.throw(_(
				"SHIFT_WINDOW_OVERRIDE_REQUIRED :: {0}"
			).format(status["message"]))
		if override_reason not in _OVERRIDE_REASONS:
			frappe.throw(_("Unknown override reason: {0}").format(override_reason))
		if override_reason == "Other" and not (override_note or "").strip():
			frappe.throw(_("Please add a short note describing the override reason."))

	user = frappe.session.user

	existing = frappe.get_all(
		"POS Opening Entry",
		filters={"user": user, "status": "Open", "docstatus": 1},
		fields=["name"],
		limit=1,
	)
	if existing:
		frappe.throw(_(f"You already have an open session: {existing[0].name}. Close it first."))

	opening_amounts = frappe.parse_json(opening_amounts) if isinstance(opening_amounts, str) else (opening_amounts or {})

	profile_doc = frappe.get_doc("POS Profile", pos_profile)

	entry = frappe.new_doc("POS Opening Entry")
	entry.pos_profile = pos_profile
	entry.company = profile_doc.company
	entry.period_start_date = now_datetime()
	entry.posting_date = today()
	entry.user = user

	for pm in profile_doc.payments:
		entry.append("balance_details", {
			"mode_of_payment": pm.mode_of_payment,
			"opening_amount": flt(opening_amounts.get(pm.mode_of_payment, 0)),
		})

	if not entry.balance_details:
		entry.append("balance_details", {
			"mode_of_payment": "Cash",
			"opening_amount": flt(opening_amounts.get("Cash", 0)),
		})

	entry.flags.ignore_permissions = True
	entry.flags.ignore_mandatory = True
	entry.flags.ignore_validate = True
	entry.flags.ignore_links = True
	entry.insert()
	frappe.db.commit()

	entry.flags.ignore_permissions = True
	entry.flags.ignore_mandatory = True
	entry.flags.ignore_validate = True
	entry.flags.ignore_links = True
	try:
		entry.submit()
	except Exception:
		# Bypass ERPNext hooks: set docstatus and status directly
		frappe.db.set_value("POS Opening Entry", entry.name, {
			"docstatus": 1,
			"status": "Open",
		})

	frappe.db.commit()

	# Create the paired Pharmacy Shift. We swallow the shift-creation error
	# so a POS session can always open — the shift can be back-linked later.
	shift_name = None
	try:
		shift_name = _create_shift_for_opening(
			entry.name,
			employee_ids=employee_ids,
			shift_type=shift_type,
			override_reason=override_reason if not status["ok"] else None,
			override_note=override_note if not status["ok"] else None,
		)
		frappe.db.commit()
	except Exception as exc:
		frappe.log_error(
			title="Pharmacy Shift creation failed for POS Opening Entry",
			message=f"opening_entry={entry.name} user={entry.user}\n{exc}",
		)

	return {
		"opening_entry": entry.name,
		"pos_profile":   pos_profile,
		"shift":         shift_name,
	}


@frappe.whitelist()
def get_session_summary(opening_entry):
	"""Return reconciliation data needed for the closing form."""
	entry = frappe.get_doc("POS Opening Entry", opening_entry)

	payment_totals = frappe.db.sql("""
		SELECT p.mode_of_payment, COALESCE(SUM(p.amount), 0) AS expected_amount
		FROM `tabSales Invoice Payment` p
		INNER JOIN `tabPOS Invoice` inv ON inv.name = p.parent
		WHERE inv.pos_profile = %(pos_profile)s
		  AND inv.docstatus = 1
		  AND inv.owner = %(user)s
		  AND TIMESTAMP(inv.posting_date, inv.posting_time) >= %(start)s
		  AND IFNULL(inv.consolidated_invoice, '') = ''
		GROUP BY p.mode_of_payment
	""", {
		"pos_profile": entry.pos_profile,
		"user": entry.user,
		"start": entry.period_start_date,
	}, as_dict=True)

	expected_by_mop = {r.mode_of_payment: flt(r.expected_amount) for r in payment_totals}
	opening_by_mop = {bd.mode_of_payment: flt(bd.opening_amount) for bd in entry.balance_details}

	# Seed the MOP list from the POS Profile so every configured payment mode
	# (Cash, Card, etc.) shows up in the close modal even when the session has
	# no sales yet and the opening entry's balance_details is thin.
	profile_payments = frappe.get_all(
		"POS Payment Method",
		filters={"parent": entry.pos_profile, "parenttype": "POS Profile"},
		fields=["mode_of_payment"],
		order_by="idx asc",
	)
	profile_mops = [p.mode_of_payment for p in profile_payments if p.mode_of_payment]

	ordered_mops = []
	for mop in profile_mops + list(opening_by_mop.keys()) + sorted(expected_by_mop.keys()):
		if mop and mop not in ordered_mops:
			ordered_mops.append(mop)
	if not ordered_mops:
		ordered_mops = ["Cash"]

	reconciliation = [
		{
			"mode_of_payment": mop,
			"opening_amount": flt(opening_by_mop.get(mop, 0)),
			"expected_amount": flt(expected_by_mop.get(mop, 0)),
		}
		for mop in ordered_mops
	]

	invoices = frappe.db.sql("""
		SELECT name, grand_total, posting_date, customer, is_return, return_against
		FROM `tabPOS Invoice`
		WHERE pos_profile = %(pos_profile)s
		  AND docstatus = 1
		  AND owner = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
		  AND IFNULL(consolidated_invoice, '') = ''
		  AND EXISTS (
			  SELECT 1 FROM `tabSales Invoice Payment`
			  WHERE parent = `tabPOS Invoice`.name
		  )
		ORDER BY posting_date, posting_time
	""", {
		"pos_profile": entry.pos_profile,
		"user": entry.user,
		"start": entry.period_start_date,
	}, as_dict=True)

	stats = frappe.db.sql("""
		SELECT COUNT(*) AS cnt, COALESCE(SUM(grand_total), 0) AS total
		FROM `tabPOS Invoice`
		WHERE pos_profile = %(pos_profile)s
		  AND docstatus = 1
		  AND owner = %(user)s
		  AND TIMESTAMP(posting_date, posting_time) >= %(start)s
	""", {
		"pos_profile": entry.pos_profile,
		"user": entry.user,
		"start": entry.period_start_date,
	}, as_dict=True)[0]

	start_date = str(entry.period_start_date)[:10]
	payments_received = frappe.db.sql("""
		SELECT mode_of_payment, COALESCE(SUM(paid_amount), 0) AS total
		FROM `tabPayment Entry`
		WHERE party_type = 'Customer'
		  AND payment_type = 'Receive'
		  AND company = %(company)s
		  AND owner = %(user)s
		  AND posting_date >= %(start_date)s
		  AND docstatus = 1
		GROUP BY mode_of_payment
	""", {
		"company": entry.company,
		"user": entry.user,
		"start_date": start_date,
	}, as_dict=True)

	# Phase 3 metadata: blind-cash close is always on; denomination grid is
	# per POS Profile; variance threshold cascades POS Profile → Pharmacy Settings.
	profile_doc = frappe.get_doc("POS Profile", entry.pos_profile)
	enable_denom = cint(getattr(profile_doc, "enable_denomination_count", 1) or 0)
	write_off    = flt(getattr(profile_doc, "write_off_amount", 0) or 0)
	if not write_off:
		write_off = flt(frappe.db.get_single_value("Pharmacy Settings", "max_cash_variance") or 0)

	return {
		"opening_entry": opening_entry,
		"pos_profile": entry.pos_profile,
		"company": entry.company,
		"period_start_date": str(entry.period_start_date),
		"invoice_count": cint(stats.get("cnt", 0)),
		"total_sales": flt(stats.get("total", 0)),
		"reconciliation": reconciliation,
		"invoices": invoices,
		"payments_received": payments_received,
		"total_received": sum(flt(p.total) for p in payments_received),
		"enable_denomination_count": enable_denom,
		"variance_threshold":        write_off,
	}


def _delete_draft_closing_entry(name):
	"""Delete a draft POS Closing Entry and its children (cleanup after a failed close)."""
	for cdt in ("POS Closing Entry Detail", "POS Closing Entry Taxes", "POS Invoice Reference"):
		frappe.db.delete(cdt, {"parent": name})
	frappe.db.delete("POS Closing Entry", {"name": name})
	frappe.db.commit()


@frappe.whitelist()
def close_pos_session(opening_entry, closing_amounts=None, force=False,
                       counted_denominations=None, blind_close=False,
                       approver_user=None, approver_pin=None, notes=""):
	"""Create and submit a POS Closing Entry, closing the session.

	Phase 3 additions:
	  - `counted_denominations`: dict {"1000": qty, "500": qty, ...}. When
	    provided, sum = cash closing amount (overrides closing_amounts["Cash"]).
	  - `blind_close`: when True, this close was done without showing the
	    cashier the expected cash. Recorded on the Pharmacy Shift for audit.
	  - `approver_user` / `approver_pin`: supervisor PIN when the cash
	    variance exceeds the allowed write-off (POS Profile → Pharmacy
	    Settings fallback).
	"""
	if not opening_entry:
		frappe.throw(_("Opening Entry is required"))

	entry_doc = frappe.get_doc("POS Opening Entry", opening_entry)

	if entry_doc.docstatus != 1 or entry_doc.status != "Open":
		frappe.throw(_("This session is not open"))

	if entry_doc.user != frappe.session.user:
		caller_roles = frappe.get_roles()
		if not any(r in caller_roles for r in ("Pharmacy Owner", "System Manager", "Pharmacy Manager")):
			frappe.throw(_("You can only close your own session"), frappe.PermissionError)

	# ── In-flight queue gate ──────────────────────────────────────────
	# Block the close if the cashier has Pharmacy Orders still sitting in
	# Pick / Review / Handover. Managers may bypass with force=1, which
	# requires a supervisor PIN since voiding in-flight work is destructive.
	from pharmacy_pos.pharmacy_pos.api.order import _in_flight_for_session
	blockers = _in_flight_for_session(opening_entry)
	if blockers:
		caller_roles = set(frappe.get_roles())
		is_manager = bool(caller_roles & {"Pharmacy Owner", "System Manager", "Pharmacy Manager"})
		if not cint(force) or not is_manager:
			frappe.throw(_(
				"{0} order(s) are still in the Pick / Review / Handover queue. "
				"Clear or void them before closing the shift."
			).format(len(blockers)), frappe.ValidationError)
		# Force path: manager + PIN required.
		if not approver_user or not approver_pin:
			frappe.throw(_(
				"Forcing close with {0} in-flight order(s) requires a supervisor PIN."
			).format(len(blockers)))
		from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
		verify_supervisor_pin(
			approver=approver_user,
			pin=approver_pin,
			action="Force Close — Void Queue",
			shift=None,
			context_amount=len(blockers),
			notes=f"opening_entry={opening_entry} voided_orders={[b['name'] for b in blockers]}",
		)
		# Void every in-flight order so nothing is silently orphaned.
		from pharmacy_pos.pharmacy_pos.api.order import cancel_order
		for b in blockers:
			try:
				cancel_order(b["name"], reason=f"Force-closed with session {opening_entry}")
			except Exception as exc:
				frappe.log_error(
					frappe.get_traceback(),
					f"Force-close void failed for {b['name']}: {exc}",
				)

	closing_amounts = frappe.parse_json(closing_amounts) if isinstance(closing_amounts, str) else (closing_amounts or {})
	counted_denominations = frappe.parse_json(counted_denominations) if isinstance(counted_denominations, str) else (counted_denominations or {})
	blind_close = bool(cint(blind_close))

	# Denomination grid overrides the Cash amount in closing_amounts.
	if counted_denominations:
		cash_total = 0.0
		for denom, qty in counted_denominations.items():
			try:
				cash_total += flt(denom) * cint(qty)
			except Exception:
				continue
		closing_amounts["Cash"] = cash_total

	# ── Variance approval gate ─────────────────────────────────────────
	# Pull cash variance (closing - expected) for the Cash MOP and compare
	# to the POS Profile's write_off_amount (fallback: Pharmacy Settings).
	try:
		shift_name = frappe.db.get_value(
			"Pharmacy Shift", {"pos_opening_entry": opening_entry}, "name",
		)
		from pharmacy_pos.pharmacy_pos.api.cash import _refresh_running_totals
		if shift_name:
			_refresh_running_totals(shift_name)
			shift = frappe.get_doc("Pharmacy Shift", shift_name)
			expected_cash = flt(shift.expected_closing_cash)
		else:
			expected_cash = 0.0

		counted_cash = flt(closing_amounts.get("Cash", 0))
		variance     = abs(counted_cash - expected_cash)

		profile = frappe.get_doc("POS Profile", entry_doc.pos_profile)
		allowed = flt(getattr(profile, "write_off_amount", 0) or 0)
		if not allowed:
			allowed = flt(frappe.db.get_single_value("Pharmacy Settings", "max_cash_variance") or 0)

		if variance > allowed > 0:
			if not approver_user or not approver_pin:
				frappe.throw(_(
					f"Cash variance of {variance:.2f} exceeds the allowed "
					f"write-off of {allowed:.2f}. Supervisor PIN approval is required."
				))
			from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
			verify_supervisor_pin(
				approver=approver_user,
				pin=approver_pin,
				action="Variance Override",
				shift=shift_name,
				context_amount=variance,
				notes=f"expected={expected_cash:.2f} counted={counted_cash:.2f} blind={blind_close}",
			)
	except frappe.ValidationError:
		raise
	except Exception as exc:
		# Non-fatal — log and continue, but don't block the close if the
		# shift wiring is somehow missing.
		frappe.log_error(title="Variance approval gate error", message=str(exc))

	# Remove any stale draft left over from a previous failed close attempt
	stale = frappe.db.get_value(
		"POS Closing Entry", {"pos_opening_entry": opening_entry, "docstatus": 0}, "name"
	)
	if stale:
		_delete_draft_closing_entry(stale)

	summary = get_session_summary(opening_entry)

	now = now_datetime()

	closing = frappe.new_doc("POS Closing Entry")
	closing.pos_opening_entry = opening_entry
	closing.pos_profile = entry_doc.pos_profile
	closing.company = entry_doc.company
	closing.period_start_date = entry_doc.period_start_date
	closing.period_end_date = now
	closing.posting_date = today()
	closing.posting_time = nowtime()
	closing.user = entry_doc.user

	for rec in summary["reconciliation"]:
		mop = rec["mode_of_payment"]
		c_amt = flt(closing_amounts.get(mop, rec["expected_amount"]))
		closing.append("payment_reconciliation", {
			"mode_of_payment": mop,
			"opening_amount": rec["opening_amount"],
			"expected_amount": rec["expected_amount"],
			"closing_amount": c_amt,
			"difference": c_amt - rec["expected_amount"],
		})

	for inv in summary["invoices"]:
		closing.append("pos_transactions", {
			"pos_invoice": inv.get("name"),
			"grand_total": inv.get("grand_total"),
			"posting_date": inv.get("posting_date"),
			"customer": inv.get("customer"),
			"is_return": inv.get("is_return"),
			"return_against": inv.get("return_against"),
		})

	closing.flags.ignore_permissions = True
	closing.flags.ignore_mandatory = True
	closing.flags.ignore_validate = True
	closing.flags.ignore_links = True
	closing.insert()
	# Commit so ERPNext's on_submit hooks can find this document via any connection
	frappe.db.commit()

	closing.flags.ignore_permissions = True
	closing.flags.ignore_mandatory = True
	closing.flags.ignore_validate = True
	closing.flags.ignore_links = True
	try:
		closing.submit()
		# on_submit → consolidate_pos_invoices() → POS Invoice Merge Log → consolidated Sales Invoice
		# with update_stock=1 → SLEs created → batch_qty updated via SerialBatchBundle.
		# Any consolidation failure is handled internally by ERPNext (sets status="Failed")
		# without raising, so closing.submit() will normally succeed.
	except Exception as exc:
		frappe.db.rollback()
		if not cint(force):
			_delete_draft_closing_entry(closing.name)
			frappe.throw(str(exc) or _("Failed to submit POS Closing Entry"))
		# Force path: bypass on_submit so the session can still be closed.
		# Stock and GL consolidation may need manual review — use retry_failed_consolidations().
		frappe.db.set_value("POS Closing Entry", closing.name, "docstatus", 1)

	frappe.db.set_value("POS Opening Entry", opening_entry, "status", "Closed")
	frappe.db.commit()

	# Close the paired Pharmacy Shift. Shift-close failures are logged but
	# don't roll back the POS Closing Entry — the accounting record is the
	# source of truth; the shift can be reconciled manually if needed.
	shift_name = None
	try:
		shift_name = _close_shift_for_opening(
			opening_entry       = opening_entry,
			closing_entry_name  = closing.name,
			closing_amounts     = closing_amounts,
			notes               = notes,
			blind_close         = blind_close,
		)
		# Persist denomination grid on the shift (Phase 3)
		if shift_name and counted_denominations:
			shift_doc = frappe.get_doc("Pharmacy Shift", shift_name)
			shift_doc.set("cash_counts", [])
			total_counted = 0.0
			for denom, qty in counted_denominations.items():
				try:
					d_val = flt(denom)
					q_val = cint(qty)
				except Exception:
					continue
				if q_val <= 0:
					continue
				sub = d_val * q_val
				total_counted += sub
				shift_doc.append("cash_counts", {
					"denomination": str(int(d_val)),
					"qty":          q_val,
					"subtotal":     sub,
				})
			shift_doc.closing_cash_counted = total_counted
			shift_doc.flags.ignore_permissions = True
			shift_doc.save()
		frappe.db.commit()
	except Exception as exc:
		frappe.log_error(
			title="Pharmacy Shift close failed for POS Closing Entry",
			message=f"opening_entry={opening_entry} closing_entry={closing.name}\n{exc}",
		)

	return {"closing_entry": closing.name, "shift": shift_name}


def retry_failed_consolidations():
	"""Retry consolidation for all Failed POS Closing Entries. Run via bench execute."""
	from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import consolidate_pos_invoices

	failed = frappe.db.sql("""
		SELECT pce.name FROM `tabPOS Closing Entry` pce
		WHERE pce.status = 'Failed' AND pce.docstatus = 1
		AND EXISTS (
			SELECT 1 FROM `tabPOS Invoice Reference` pir
			WHERE pir.parent = pce.name
			AND EXISTS (
				SELECT 1 FROM `tabPOS Invoice` pi
				WHERE pi.name = pir.pos_invoice
				AND IFNULL(pi.consolidated_invoice,'') = ''
				AND pi.docstatus = 1
			)
		)
	""", as_dict=True)

	for row in failed:
		ce = frappe.get_doc("POS Closing Entry", row.name)
		try:
			consolidate_pos_invoices(closing_entry=ce)
			frappe.db.commit()
			ce.reload()
			frappe.errprint(f"{row.name}: {ce.status}")
		except Exception as e:
			frappe.db.rollback()
			frappe.errprint(f"{row.name}: ERROR - {e}")


def fix_batch_sle_missing_batch_no():
	"""
	Repair tool: fix consolidated Sales Invoice SLEs where batch_no is NULL
	for items that are batch-tracked.  Run via:
	  bench --site <site> execute pharmacy_pos.pharmacy_pos.api.pos.fix_batch_sle_missing_batch_no

	What it does:
	1. Finds submitted POS Invoices whose items have batch_no set.
	2. Looks at the consolidated Sales Invoice for each such POS Invoice.
	3. For each Sales Invoice item that has a matching POS Invoice item with batch_no,
	   updates the SLE and SerialBatchBundle to include batch_no.
	4. Updates tabBatch.batch_qty by recalculating from SLEs.
	"""
	# Find all POS Invoice items with batch_no (docstatus=1, consolidated)
	psi_items = frappe.db.sql("""
		SELECT
			pi.name         AS pos_invoice,
			pi.consolidated_invoice,
			pii.item_code,
			pii.batch_no,
			pii.qty,
			pii.warehouse
		FROM `tabPOS Invoice` pi
		INNER JOIN `tabPOS Invoice Item` pii ON pii.parent = pi.name
		WHERE pi.docstatus = 1
		  AND IFNULL(pi.consolidated_invoice, '') != ''
		  AND IFNULL(pii.batch_no, '') != ''
	""", as_dict=True)

	if not psi_items:
		frappe.errprint("No POS Invoice items with batch_no found — nothing to repair.")
		return

	frappe.errprint(f"Found {len(psi_items)} POS Invoice item(s) with batch_no.")

	fixed_batches = set()

	for row in psi_items:
		# Find SLE for the consolidated invoice that has batch_no = NULL
		sles = frappe.db.sql("""
			SELECT name, batch_no, actual_qty
			FROM `tabStock Ledger Entry`
			WHERE voucher_type = 'Sales Invoice'
			  AND voucher_no   = %(inv)s
			  AND item_code    = %(item)s
			  AND IFNULL(batch_no, '') = ''
			  AND is_cancelled = 0
		""", {"inv": row.consolidated_invoice, "item": row.item_code}, as_dict=True)

		for sle in sles:
			frappe.errprint(
				f"  Patching SLE {sle.name}: {row.consolidated_invoice} / "
				f"{row.item_code} batch={row.batch_no} qty={sle.actual_qty}"
			)
			frappe.db.set_value("Stock Ledger Entry", sle.name, "batch_no", row.batch_no, update_modified=False)
			fixed_batches.add((row.item_code, row.batch_no))

	frappe.db.commit()

	# Recalculate tabBatch.batch_qty for each affected batch from SLEs
	for item_code, batch_no in fixed_batches:
		result = frappe.db.sql("""
			SELECT COALESCE(SUM(actual_qty), 0)
			FROM `tabStock Ledger Entry`
			WHERE item_code = %(item)s AND batch_no = %(batch)s AND is_cancelled = 0
		""", {"item": item_code, "batch": batch_no})
		new_qty = flt(result[0][0]) if result else 0
		frappe.db.set_value("Batch", batch_no, "batch_qty", new_qty, update_modified=False)
		frappe.errprint(f"  Updated Batch {batch_no} ({item_code}): batch_qty = {new_qty}")

	frappe.db.commit()
	frappe.errprint("Done.")


@frappe.whitelist()
def get_session_check():
	"""Lightweight check for the POS page banner: does current user have an open session?"""
	user = frappe.session.user
	entries = frappe.get_all(
		"POS Opening Entry",
		filters={"user": user, "status": "Open", "docstatus": 1},
		fields=["name", "pos_profile", "period_start_date"],
		order_by="creation desc",
		limit=1,
	)
	if not entries:
		return {"has_session": False}

	e = entries[0]
	cnt_row = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabPOS Invoice`
		   WHERE pos_profile=%s AND owner=%s AND docstatus=1
		     AND TIMESTAMP(posting_date,posting_time) >= %s""",
		(e.pos_profile, user, e.period_start_date),
	)
	return {
		"has_session":    True,
		"opening_entry":  e.name,
		"pos_profile":    e.pos_profile or "",
		"invoice_count":  cint(cnt_row[0][0]) if cnt_row else 0,
	}


@frappe.whitelist()
def get_companies():
	"""List companies for POS Profile creation."""
	return frappe.get_all("Company", fields=["name", "default_currency"], order_by="name")


@frappe.whitelist()
def get_warehouses(company):
	"""List non-group warehouses for a company."""
	if not company:
		return []
	return frappe.get_all(
		"Warehouse",
		filters={"company": company, "is_group": 0, "disabled": 0},
		fields=["name"],
		order_by="name",
	)


@frappe.whitelist()
def get_pos_profile_defaults(company):
	"""Return all dropdowns needed to fill the POS Profile creation form for a given company."""
	if not company:
		return {}

	currency = frappe.db.get_value("Company", company, "default_currency") or "PKR"

	price_lists = frappe.get_all(
		"Price List",
		filters={"selling": 1, "enabled": 1},
		fields=["name"],
		order_by="name",
	)

	tax_templates = frappe.get_all(
		"Sales Taxes and Charges Template",
		filters={"company": company, "disabled": 0},
		fields=["name", "title"],
		order_by="name",
	)

	income_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "account_type": "Income Account", "is_group": 0, "disabled": 0},
		fields=["name"],
		order_by="name",
	)
	if not income_accounts:
		income_accounts = frappe.get_all(
			"Account",
			filters={"company": company, "root_type": "Income", "is_group": 0, "disabled": 0},
			fields=["name"],
			order_by="name",
		)

	cash_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "account_type": ["in", ["Cash", "Bank"]], "is_group": 0, "disabled": 0},
		fields=["name", "account_type"],
		order_by="name",
	)

	write_off_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "root_type": ["in", ["Expense", "Income"]], "is_group": 0, "disabled": 0},
		fields=["name"],
		order_by="name",
	)

	cost_centers = frappe.get_all(
		"Cost Center",
		filters={"company": company, "is_group": 0, "disabled": 0},
		fields=["name"],
		order_by="name",
	)

	customers = frappe.get_all(
		"Customer",
		filters={"disabled": 0},
		fields=["name", "customer_name"],
		order_by="customer_name",
		limit=200,
	)

	print_formats = frappe.get_all(
		"Print Format",
		filters={"doc_type": "POS Invoice", "disabled": 0},
		fields=["name"],
		order_by="name",
	)

	# company defaults
	company_doc = frappe.get_doc("Company", company)
	defaults = {
		"default_income_account":   company_doc.default_income_account or "",
		"default_cost_center":      company_doc.cost_center or "",
		"default_cash_account":     company_doc.default_cash_account or "",
		"write_off_account":        company_doc.write_off_account or "",
	}

	return {
		"currency":           currency,
		"price_lists":        price_lists,
		"tax_templates":      tax_templates,
		"income_accounts":    income_accounts,
		"cash_accounts":      cash_accounts,
		"write_off_accounts": write_off_accounts,
		"cost_centers":       cost_centers,
		"customers":          customers,
		"print_formats":      print_formats,
		"defaults":           defaults,
	}


@frappe.whitelist()
def create_pos_profile(
	profile_name, company, warehouse, payments=None,
	selling_price_list=None, customer=None, taxes_and_charges=None,
	income_account=None, write_off_account=None, write_off_cost_center=None,
	account_for_change_amount=None, cost_center=None, print_format=None,
	write_off_limit=5.0, apply_discount_on="Grand Total",
	allow_rate_change=1, allow_discount_change=1, validate_stock_on_save=1,
	hide_unavailable_items=0, allow_partial_payment=1, disable_rounded_total=0,
	print_receipt_on_order_complete=0,
):
	"""Create a full POS Profile from the pharmacy portal."""
	allowed = {"Pharmacy Owner", "System Manager", "Pharmacy Manager"}
	if not allowed & set(frappe.get_roles()):
		frappe.throw(_("Only Pharmacy Owner or Manager can create POS Profiles"), frappe.PermissionError)

	profile_name = (profile_name or "").strip()
	if not profile_name:
		frappe.throw(_("Profile name is required"))
	if frappe.db.exists("POS Profile", profile_name):
		frappe.throw(_("A POS Profile named '{0}' already exists").format(profile_name))
	if not company or not frappe.db.exists("Company", company):
		frappe.throw(_("Valid company is required"))
	if not warehouse or not frappe.db.exists("Warehouse", warehouse):
		frappe.throw(_("Valid warehouse is required"))

	payments = frappe.parse_json(payments) if isinstance(payments, str) else (payments or [])
	if not payments:
		payments = ["Cash", "Credit"]

	cash_acc = (
		frappe.db.get_value("Company", company, "default_cash_account")
		or frappe.db.get_value("Account", {"account_type": "Cash", "company": company, "is_group": 0}, "name")
	)

	_ensure_mop_accounts(company, payments, cash_acc)

	# resolve price list
	if not selling_price_list:
		selling_price_list = (
			frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name") or "Standard Selling"
		)

	profile = frappe.new_doc("POS Profile")
	profile.name      = profile_name
	profile.company   = company
	profile.warehouse = warehouse
	profile.currency  = frappe.db.get_value("Company", company, "default_currency") or "PKR"
	profile.selling_price_list = selling_price_list

	if customer and frappe.db.exists("Customer", customer):
		profile.customer = customer
	if taxes_and_charges and frappe.db.exists("Sales Taxes and Charges Template", taxes_and_charges):
		profile.taxes_and_charges = taxes_and_charges
	if income_account and frappe.db.exists("Account", income_account):
		profile.income_account = income_account
	if write_off_account and frappe.db.exists("Account", write_off_account):
		profile.write_off_account = write_off_account
	if write_off_cost_center and frappe.db.exists("Cost Center", write_off_cost_center):
		profile.write_off_cost_center = write_off_cost_center
	if account_for_change_amount and frappe.db.exists("Account", account_for_change_amount):
		profile.account_for_change_amount = account_for_change_amount
	if cost_center and frappe.db.exists("Cost Center", cost_center):
		profile.cost_center = cost_center
	if print_format and frappe.db.exists("Print Format", print_format):
		profile.print_format = print_format

	profile.write_off_limit                = flt(write_off_limit or 5.0)
	profile.apply_discount_on             = apply_discount_on or "Grand Total"
	profile.allow_rate_change             = cint(allow_rate_change)
	profile.allow_discount_change         = cint(allow_discount_change)
	profile.validate_stock_on_save        = cint(validate_stock_on_save)
	profile.hide_unavailable_items        = cint(hide_unavailable_items)
	profile.allow_partial_payment         = cint(allow_partial_payment)
	profile.disable_rounded_total         = cint(disable_rounded_total)
	profile.print_receipt_on_order_complete = cint(print_receipt_on_order_complete)

	receivable_acc = (
		frappe.db.get_value("Company", company, "default_receivable_account")
		or frappe.db.get_value("Account", {"company": company, "account_type": "Receivable", "is_group": 0}, "name")
	)
	for mop_name in payments:
		if mop_name.lower() == "credit":
			acc = receivable_acc or cash_acc
		else:
			acc = (
				frappe.db.get_value("Mode of Payment Account", {"parent": mop_name, "company": company}, "default_account")
				or cash_acc
			)
		profile.append("payments", {
			"mode_of_payment": mop_name,
			"account":         acc,
			"default":         1 if mop_name == "Cash" else 0,
		})

	profile.flags.ignore_permissions = True
	profile.flags.ignore_mandatory   = True
	profile.insert()
	frappe.db.commit()
	return {"name": profile.name}


@frappe.whitelist()
def get_modes_of_payment():
	"""Return all enabled Modes of Payment."""
	return frappe.get_all("Mode of Payment", filters={"enabled": 1}, fields=["name"], order_by="name")


@frappe.whitelist()
def get_pos_profile_detail(pos_profile):
	"""Return full POS Profile fields for the edit modal."""
	allowed = {"Pharmacy Owner", "System Manager", "Pharmacy Manager"}
	if not allowed & set(frappe.get_roles()):
		frappe.throw(_("Permission denied"), frappe.PermissionError)
	if not frappe.db.exists("POS Profile", pos_profile):
		frappe.throw(_("POS Profile not found: {0}").format(pos_profile))

	p = frappe.get_doc("POS Profile", pos_profile)
	return {
		"name":                        p.name,
		"company":                     p.company or "",
		"warehouse":                   p.warehouse or "",
		"selling_price_list":          p.selling_price_list or "",
		"customer":                    p.customer or "",
		"taxes_and_charges":           p.taxes_and_charges or "",
		"income_account":              p.income_account or "",
		"write_off_account":           p.write_off_account or "",
		"write_off_cost_center":       p.write_off_cost_center or "",
		"account_for_change_amount":   p.account_for_change_amount or "",
		"cost_center":                 p.cost_center or "",
		"print_format":                p.print_format or "",
		"write_off_limit":             flt(p.write_off_limit or 5.0),
		"apply_discount_on":           p.apply_discount_on or "Grand Total",
		"allow_rate_change":           cint(p.allow_rate_change),
		"allow_discount_change":       cint(p.allow_discount_change),
		"validate_stock_on_save":      cint(p.validate_stock_on_save),
		"hide_unavailable_items":      cint(p.hide_unavailable_items),
		"allow_partial_payment":       cint(p.allow_partial_payment),
		"disable_rounded_total":       cint(p.disable_rounded_total),
		"payments": [
			{"mode_of_payment": row.mode_of_payment, "default": cint(row.default)}
			for row in (p.payments or [])
		],
	}


@frappe.whitelist()
def update_pos_profile(
	pos_profile, warehouse, selling_price_list=None, customer=None,
	taxes_and_charges=None, income_account=None, write_off_account=None,
	write_off_cost_center=None, account_for_change_amount=None, cost_center=None,
	print_format=None, write_off_limit=5.0, apply_discount_on="Grand Total",
	allow_rate_change=1, allow_discount_change=1, validate_stock_on_save=1,
	hide_unavailable_items=0, allow_partial_payment=1, disable_rounded_total=0,
	payments=None,
):
	"""Update an existing POS Profile."""
	allowed = {"Pharmacy Owner", "System Manager", "Pharmacy Manager"}
	if not allowed & set(frappe.get_roles()):
		frappe.throw(_("Permission denied"), frappe.PermissionError)
	if not frappe.db.exists("POS Profile", pos_profile):
		frappe.throw(_("POS Profile not found: {0}").format(pos_profile))
	if not warehouse or not frappe.db.exists("Warehouse", warehouse):
		frappe.throw(_("Valid warehouse is required"))

	payments = frappe.parse_json(payments) if isinstance(payments, str) else (payments or [])
	p = frappe.get_doc("POS Profile", pos_profile)
	company = p.company

	p.warehouse = warehouse
	if selling_price_list and frappe.db.exists("Price List", selling_price_list):
		p.selling_price_list = selling_price_list
	elif not p.selling_price_list:
		# Ensure profile always has a price list — required for POS Invoice
		p.selling_price_list = (
			frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name")
			or "Standard Selling"
		)
	if customer and frappe.db.exists("Customer", customer):
		p.customer = customer
	elif not customer:
		p.customer = ""
	if taxes_and_charges and frappe.db.exists("Sales Taxes and Charges Template", taxes_and_charges):
		p.taxes_and_charges = taxes_and_charges
	elif not taxes_and_charges:
		p.taxes_and_charges = ""
	if income_account and frappe.db.exists("Account", income_account):
		p.income_account = income_account
	if write_off_account and frappe.db.exists("Account", write_off_account):
		p.write_off_account = write_off_account
	if write_off_cost_center and frappe.db.exists("Cost Center", write_off_cost_center):
		p.write_off_cost_center = write_off_cost_center
	if account_for_change_amount and frappe.db.exists("Account", account_for_change_amount):
		p.account_for_change_amount = account_for_change_amount
	if cost_center and frappe.db.exists("Cost Center", cost_center):
		p.cost_center = cost_center
	if print_format and frappe.db.exists("Print Format", print_format):
		p.print_format = print_format

	p.write_off_limit            = flt(write_off_limit or 5.0)
	p.apply_discount_on          = apply_discount_on or "Grand Total"
	p.allow_rate_change          = cint(allow_rate_change)
	p.allow_discount_change      = cint(allow_discount_change)
	p.validate_stock_on_save     = cint(validate_stock_on_save)
	p.hide_unavailable_items     = cint(hide_unavailable_items)
	p.allow_partial_payment      = cint(allow_partial_payment)
	p.disable_rounded_total      = cint(disable_rounded_total)

	if payments:
		cash_acc = (
			frappe.db.get_value("Company", company, "default_cash_account")
			or frappe.db.get_value("Account", {"account_type": "Cash", "company": company, "is_group": 0}, "name")
		)
		receivable_acc = (
			frappe.db.get_value("Company", company, "default_receivable_account")
			or frappe.db.get_value("Account", {"company": company, "account_type": "Receivable", "is_group": 0}, "name")
		)
		payment_names = [pm if isinstance(pm, str) else pm.get("mode_of_payment") for pm in payments]
		_ensure_mop_accounts(company, payment_names, cash_acc)
		p.payments = []
		for pm in payments:
			mop_name   = pm if isinstance(pm, str) else pm.get("mode_of_payment")
			is_default = 0 if isinstance(pm, str) else cint(pm.get("default", 0))
			if mop_name.lower() == "credit":
				acc = receivable_acc or cash_acc
			else:
				acc = (
					frappe.db.get_value("Mode of Payment Account", {"parent": mop_name, "company": company}, "default_account")
					or cash_acc
				)
			p.append("payments", {
				"mode_of_payment": mop_name,
				"account":         acc,
				"default":         is_default,
			})

	p.flags.ignore_permissions = True
	p.flags.ignore_mandatory   = True
	p.save()
	frappe.db.commit()
	return {"name": p.name}


@frappe.whitelist()
def setup_mode_of_payment_accounts():
	"""Run the account-setup helper from the browser (Pharmacy Owner / System Manager only)."""
	allowed = {"Pharmacy Owner", "System Manager", "Pharmacy Manager"}
	if not allowed & set(frappe.get_roles()):
		frappe.throw(_("Only Pharmacy Owner or Manager can run this setup"), frappe.PermissionError)
	from pharmacy_pos.setup import _set_mode_of_payment_accounts
	_set_mode_of_payment_accounts()
	return {"status": "ok"}


def _ensure_mop_accounts(company, payment_names, fallback_account):
	"""Ensure each Mode of Payment exists and has a default account for the given company."""
	for mop_name in payment_names:
		if not frappe.db.exists("Mode of Payment", mop_name):
			mop = frappe.new_doc("Mode of Payment")
			mop.mode_of_payment = mop_name
			mop.type = "Cash" if mop_name == "Cash" else "General"
			mop.flags.ignore_permissions = True
			mop.insert()

		if not fallback_account:
			continue
		existing = frappe.db.get_value(
			"Mode of Payment Account", {"parent": mop_name, "company": company}, "name"
		)
		if not existing:
			try:
				mop_doc = frappe.get_doc("Mode of Payment", mop_name)
				mop_doc.append("accounts", {"company": company, "default_account": fallback_account})
				mop_doc.flags.ignore_permissions = True
				mop_doc.save()
			except Exception:
				pass
	frappe.db.commit()


# ── Mode of Payment Management ──────────────────────────────────────────────

@frappe.whitelist()
def get_payment_modes():
	"""Return all Mode of Payment records with per-company account mappings."""
	_check_mop_permission()

	modes = frappe.get_all(
		"Mode of Payment",
		fields=["name", "type", "enabled"],
		order_by="name asc",
	)
	companies = frappe.get_all("Company", fields=["name", "abbr"], order_by="name asc")

	result = []
	for m in modes:
		accounts = frappe.get_all(
			"Mode of Payment Account",
			filters={"parent": m.name},
			fields=["company", "default_account"],
			order_by="company asc",
		)
		result.append({
			"name":     m.name,
			"type":     m.type or "General",
			"enabled":  cint(m.enabled if m.enabled is not None else 1),
			"accounts": [{"company": a.company, "account": a.default_account} for a in accounts],
		})

	return {
		"modes":     result,
		"companies": [{"name": c.name, "abbr": c.abbr} for c in companies],
	}


@frappe.whitelist()
def get_accounts_for_company(company, search=None):
	"""Return non-group active accounts for a company (used for payment mode mapping)."""
	_check_mop_permission()
	filters = {"company": company, "is_group": 0, "disabled": 0}
	if search:
		filters["name"] = ["like", f"%{search}%"]
	accounts = frappe.get_all(
		"Account",
		filters=filters,
		fields=["name", "account_type"],
		order_by="name asc",
		limit=100,
	)
	return [{"name": a.name, "type": a.account_type or ""} for a in accounts]


@frappe.whitelist()
def get_parent_accounts_for_company(company):
	"""Return group accounts for a company (used as parent account options when creating accounts)."""
	_check_mop_permission()
	accounts = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 1, "disabled": 0},
		fields=["name", "account_type"],
		order_by="name asc",
		limit=200,
	)
	return [{"name": a.name, "type": a.account_type or ""} for a in accounts]


@frappe.whitelist()
def create_account_for_company(account_name, company, parent_account, account_type=None, currency=None):
	"""Create a new leaf Account under the given parent for the company."""
	_check_mop_permission()

	account_name = (account_name or "").strip()
	if not account_name:
		frappe.throw(_("Account Name is required"))
	if not frappe.db.exists("Company", company):
		frappe.throw(_("Company not found: {0}").format(company))
	if not frappe.db.exists("Account", parent_account):
		frappe.throw(_("Parent Account not found: {0}").format(parent_account))

	abbr = frappe.db.get_value("Company", company, "abbr")
	full_name = f"{account_name} - {abbr}"
	if frappe.db.exists("Account", full_name):
		frappe.throw(_("Account '{0}' already exists").format(full_name))

	doc = frappe.new_doc("Account")
	doc.account_name = account_name
	doc.company = company
	doc.parent_account = parent_account
	doc.is_group = 0
	if account_type:
		doc.account_type = account_type
	if currency:
		doc.account_currency = currency

	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()
	return {"name": doc.name, "account_name": doc.account_name}


@frappe.whitelist()
def save_payment_mode(mode_of_payment, mode_type="General", accounts=None, enabled=1):
	"""Create or update a Mode of Payment and its per-company account rows."""
	_check_mop_permission()

	mode_of_payment = (mode_of_payment or "").strip()
	if not mode_of_payment:
		frappe.throw(_("Mode of Payment name is required"))

	mode_type = mode_type or "General"
	accounts = frappe.parse_json(accounts) if isinstance(accounts, str) else (accounts or [])

	if frappe.db.exists("Mode of Payment", mode_of_payment):
		doc = frappe.get_doc("Mode of Payment", mode_of_payment)
		doc.type = mode_type
		doc.enabled = cint(enabled)
	else:
		doc = frappe.new_doc("Mode of Payment")
		doc.mode_of_payment = mode_of_payment
		doc.type = mode_type
		doc.enabled = cint(enabled)

	# Replace account rows entirely
	doc.set("accounts", [])
	for row in accounts:
		company = (row.get("company") or "").strip()
		account = (row.get("account") or "").strip()
		if company and account:
			if not frappe.db.exists("Company", company):
				frappe.throw(_("Company not found: {0}").format(company))
			if not frappe.db.exists("Account", account):
				frappe.throw(_("Account not found: {0}").format(account))
			doc.append("accounts", {"company": company, "default_account": account})

	doc.flags.ignore_permissions = True
	if doc.is_new():
		doc.insert()
	else:
		doc.save()

	frappe.db.commit()
	return {"name": doc.name}


@frappe.whitelist()
def delete_payment_mode(mode_of_payment):
	"""Delete a Mode of Payment (Pharmacy Owner / System Manager only)."""
	if not {"Pharmacy Owner", "System Manager"} & set(frappe.get_roles()):
		frappe.throw(_("Only Pharmacy Owner or System Manager can delete payment modes"),
		             frappe.PermissionError)

	if not frappe.db.exists("Mode of Payment", mode_of_payment):
		frappe.throw(_("Mode of Payment '{0}' not found").format(mode_of_payment))

	# Block deletion if used in POS Profiles
	used_in = frappe.db.get_value(
		"POS Payment Method", {"mode_of_payment": mode_of_payment}, "parent"
	)
	if used_in:
		frappe.throw(_(
			"Cannot delete '{0}' — it is used in POS Profile '{1}'"
		).format(mode_of_payment, used_in))

	frappe.delete_doc("Mode of Payment", mode_of_payment, ignore_permissions=True)
	frappe.db.commit()
	return {"status": "deleted"}


def _check_mop_permission():
	allowed = {"Pharmacy Owner", "System Manager", "Pharmacy Manager"}
	if not allowed & set(frappe.get_roles()):
		frappe.throw(_("Permission denied"), frappe.PermissionError)
