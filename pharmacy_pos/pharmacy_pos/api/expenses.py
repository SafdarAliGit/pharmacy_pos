"""Expenses & Drawings API.

Shape of a Pharmacy Expense in this module:
    Dr. <expense_account>    (or drawing equity account)
    Cr. <paid_from_account>  (cash/bank account resolved from Mode of Payment)

Shift-tied entries auto-attach to the current open shift so end-of-shift cash
reconciliation stays accurate. Admin entries (recorded from
/pharmacy/expenses) pass ``skip_shift=True`` and are standalone.

Supervisor PIN approval: required when
    (type == "Drawing")  OR  (amount > threshold for the type)
Thresholds live on Pharmacy Settings (``expense_approval_threshold``,
``drawing_approval_threshold``).

Void path mirrors ERPNext convention: ``void_expense`` cancels the Journal
Entry and cancels the Pharmacy Expense doc. The audit trail (voided_by,
voided_on, void_reason) stays on the row.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime, today


# --------------------------------------------------------------------------- #
# Config / lookups                                                             #
# --------------------------------------------------------------------------- #


def _settings():
	return frappe.get_single("Pharmacy Settings")


def _default_company():
	return (
		frappe.db.get_single_value("Global Defaults", "default_company")
		or frappe.db.get_value("Company", {}, "name", order_by="creation asc")
		or ""
	)


def _get_open_shift_for_user(user=None):
	user = user or frappe.session.user
	return frappe.db.get_value(
		"Pharmacy Shift",
		{"cashier": user, "shift_status": "Open"},
		"name",
	)


def _resolve_mop_account(mode_of_payment, company, shift_doc=None):
	"""Return the GL account tied to `mode_of_payment` for `company`.

	Resolution order (ERPNext canonical sources first):

	  1. `Mode of Payment Account` child row for (mop, company).
	  2. `Pharmacy Settings → payment_mode_accounts` override row.
	  3. For the special "Cash" mode only:
	     a. Till account of the currently-attached open shift
	        (`shift_ops._get_till_account`) — so a cashier's cash expense
	        credits the drawer the cash physically came from and the GL
	        mirrors reality.
	     b. `Pharmacy Settings → cash_safe_account` — for admin / standalone
	        entries recorded without an open shift.
	     c. Any Cash-type leaf account on the company — last-ditch fallback.
	"""
	if not mode_of_payment:
		return ""
	acc = frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": mode_of_payment, "company": company},
		"default_account",
	)
	if acc:
		return acc
	try:
		s = _settings()
		for row in (getattr(s, "payment_mode_accounts", []) or []):
			if (row.mode_of_payment or "").strip() == mode_of_payment and row.account:
				return row.account
		if (mode_of_payment or "").strip().lower() == "cash":
			if shift_doc:
				try:
					from pharmacy_pos.pharmacy_pos.api.shift_ops import _get_till_account
					till, _c = _get_till_account(shift_doc)
					if till:
						return till
				except Exception:
					pass
			cash_safe = (getattr(s, "cash_safe_account", "") or "").strip()
			if cash_safe and frappe.db.exists("Account", cash_safe):
				return cash_safe
			fallback = frappe.db.get_value(
				"Account",
				{"company": company, "is_group": 0, "account_type": "Cash", "disabled": 0},
				"name",
				order_by="creation asc",
			)
			if fallback:
				return fallback
	except Exception:
		pass
	return ""


def _resolve_category_account(label, transaction_type):
	"""Look up the GL account for a given category / drawing label."""
	s = _settings()
	table = (s.drawing_accounts if transaction_type == "Drawing" else s.expense_categories) or []
	needle = (label or "").strip().lower()
	for row in table:
		if (row.label or "").strip().lower() == needle and row.account:
			return row.account
	return ""


@frappe.whitelist()
def get_expense_config():
	"""Everything the frontend needs to render the quick-entry modal and the
	/pharmacy/expenses dashboard on first paint.

	Returns:
	    categories[]           — [{label, account}] rows with an account set (shown to cashier)
	    drawing_accounts[]     — same shape for drawings
	    expense_threshold       — currency
	    drawing_threshold       — currency
	    modes_of_payment[]     — all configured MoPs ({name, type}) — all allowed for expenses
	    companies[]            — [{name, abbr}] for admin use
	    default_company        — prefill
	    open_shift             — current user's open shift name, or ''
	    currency_symbol
	"""
	s = _settings()
	company = _default_company()
	categories = [
		{"label": r.label, "account": r.account}
		for r in (s.expense_categories or []) if r.label and r.account
	]
	drawing_accounts = [
		{"label": r.label, "account": r.account}
		for r in (s.drawing_accounts or []) if r.label and r.account
	]
	mops = frappe.get_all(
		"Mode of Payment",
		filters={"enabled": 1},
		fields=["name", "type"],
		order_by="name asc",
	)
	# Guarantee "Cash" is always offered on the expense modal even when
	# ERPNext has no enabled Cash Mode of Payment. _resolve_mop_account
	# falls back to the pharmacy's cash safe / first Cash-type account.
	if not any((m.name or "").strip().lower() == "cash" for m in mops):
		mops = [frappe._dict({"name": "Cash", "type": "Cash"})] + list(mops)
	companies = frappe.get_all(
		"Company", fields=["name", "abbr"], order_by="creation asc"
	)
	return {
		"categories":         categories,
		"drawing_accounts":   drawing_accounts,
		"expense_threshold":  flt(getattr(s, "expense_approval_threshold", 0) or 0),
		"drawing_threshold":  flt(getattr(s, "drawing_approval_threshold", 0) or 0),
		"modes_of_payment":   [{"name": m.name, "type": m.type or "General"} for m in mops],
		"companies":          [{"name": c.name, "abbr": c.abbr} for c in companies],
		"default_company":    company,
		"open_shift":         _get_open_shift_for_user() or "",
		"currency_symbol":    getattr(s, "currency_symbol", "₨") or "₨",
	}


@frappe.whitelist()
def get_settings_editor_data():
	"""Payload for the Pharmacy Settings-side editor of expense categories +
	drawing accounts (used on the /pharmacy/expenses page's Settings tab).

	Returns the raw rows (including unmapped-account rows) + lookup data for
	the inline "+ New Account" picker so admins can create a leaf Account in
	one click.
	"""
	s = _settings()
	company = _default_company()
	# Expense parent groups (any Expense root group) for the inline creator
	expense_parents = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 1, "root_type": "Expense", "disabled": 0},
		fields=["name"], order_by="name asc", limit=200,
	) if company else []
	equity_parents = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 1, "root_type": "Equity", "disabled": 0},
		fields=["name"], order_by="name asc", limit=200,
	) if company else []
	# Leaf (non-group) accounts for the inline account picker on each row.
	expense_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0, "root_type": "Expense", "disabled": 0},
		fields=["name"], order_by="name asc", limit=500,
	) if company else []
	equity_accounts = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0, "root_type": "Equity", "disabled": 0},
		fields=["name"], order_by="name asc", limit=500,
	) if company else []
	return {
		"expense_categories":  [{"label": r.label, "account": r.account or ""} for r in (s.expense_categories or [])],
		"drawing_accounts":    [{"label": r.label, "account": r.account or ""} for r in (s.drawing_accounts or [])],
		"expense_threshold":   flt(getattr(s, "expense_approval_threshold", 0) or 0),
		"drawing_threshold":   flt(getattr(s, "drawing_approval_threshold", 0) or 0),
		"company":             company,
		"expense_parents":     [p.name for p in expense_parents],
		"equity_parents":      [p.name for p in equity_parents],
		"expense_accounts":    [a.name for a in expense_accounts],
		"equity_accounts":     [a.name for a in equity_accounts],
	}


@frappe.whitelist()
def save_settings(expense_categories=None, drawing_accounts=None,
                  expense_threshold=None, drawing_threshold=None):
	"""Persist expense/drawing config changes from the /pharmacy/expenses
	Settings tab. Role-restricted — only admins hit this path."""
	_assert_can_manage_settings()

	s = _settings()
	expense_categories = frappe.parse_json(expense_categories) if isinstance(expense_categories, str) else (expense_categories or [])
	drawing_accounts   = frappe.parse_json(drawing_accounts)   if isinstance(drawing_accounts,   str) else (drawing_accounts   or [])

	s.set("expense_categories", [])
	for row in expense_categories:
		label = (row.get("label") or "").strip()
		account = (row.get("account") or "").strip()
		if not label:
			continue
		s.append("expense_categories", {"label": label, "account": account})

	s.set("drawing_accounts", [])
	for row in drawing_accounts:
		label = (row.get("label") or "").strip()
		account = (row.get("account") or "").strip()
		if not label:
			continue
		s.append("drawing_accounts", {"label": label, "account": account})

	if expense_threshold is not None:
		s.expense_approval_threshold = flt(expense_threshold)
	if drawing_threshold is not None:
		s.drawing_approval_threshold = flt(drawing_threshold)

	s.flags.ignore_permissions = True
	s.save()
	frappe.db.commit()
	return {"ok": True}


# --------------------------------------------------------------------------- #
# Permission helpers                                                           #
# --------------------------------------------------------------------------- #


_ADMIN_ROLES = {"Pharmacy Manager", "Pharmacy Owner", "System Manager"}


def _user_roles(user=None):
	return set(frappe.get_roles(user or frappe.session.user))


def _assert_can_manage_settings():
	if _ADMIN_ROLES & _user_roles():
		return
	frappe.throw(_("Only Pharmacy Manager / Owner can edit expense settings."))


def _can_void(user=None):
	return bool(_ADMIN_ROLES & _user_roles(user))


# --------------------------------------------------------------------------- #
# Journal Entry posting                                                        #
# --------------------------------------------------------------------------- #


def _post_expense_je(company, debit_account, credit_account, amount, remark):
	"""2-leg Journal Entry: Dr debit_account, Cr credit_account.
	Returns the submitted JE name."""
	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.posting_date = today()
	je.company      = company
	je.user_remark  = (remark or "")[:140]
	je.append("accounts", {
		"account": debit_account,
		"debit_in_account_currency":  flt(amount),
		"credit_in_account_currency": 0,
	})
	je.append("accounts", {
		"account": credit_account,
		"credit_in_account_currency": flt(amount),
		"debit_in_account_currency":  0,
	})
	je.flags.ignore_permissions = True
	je.insert()
	je.submit()
	return je.name


# --------------------------------------------------------------------------- #
# Record                                                                       #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def record_expense(
	transaction_type,
	category,
	amount,
	mode_of_payment,
	reason="",
	company="",
	skip_shift=0,
	approver_user=None,
	approver_pin=None,
	expense_account="",
	paid_from_account="",
):
	"""Create + submit a Pharmacy Expense and its paired Journal Entry.

	transaction_type ∈ {"Expense", "Drawing"}.
	Shift auto-attaches when the recorder has an open shift, unless
	``skip_shift`` is truthy (admin path from /pharmacy/expenses).
	Supervisor PIN enforcement:
	  * Drawings — always required when ``drawing_approval_threshold`` is 0;
	    otherwise required above that threshold.
	  * Expenses — required above ``expense_approval_threshold`` only (0 = never).
	"""
	transaction_type = (transaction_type or "").strip()
	if transaction_type not in ("Expense", "Drawing"):
		frappe.throw(_("transaction_type must be 'Expense' or 'Drawing'."))

	try:
		amount = flt(amount)
	except Exception:
		amount = 0.0
	if amount <= 0:
		frappe.throw(_("Amount must be greater than zero."))

	category = (category or "").strip()
	if not category:
		frappe.throw(_("Category is required."))

	mode_of_payment = (mode_of_payment or "").strip()
	if not mode_of_payment:
		frappe.throw(_("Mode of Payment is required."))

	company = (company or "").strip() or _default_company()
	if not company:
		frappe.throw(_("Company could not be resolved. Set a default company in Global Defaults."))

	# Resolve debit account (expense / equity)
	debit_account = (expense_account or "").strip() or _resolve_category_account(category, transaction_type)
	if not debit_account:
		frappe.throw(_(
			"No GL account is mapped to category '{0}'. Open /pharmacy/expenses → Settings tab and map an account."
		).format(category))

	# Resolve shift (unless caller asked to skip) — do this BEFORE account
	# resolution so Cash can land on the correct till account.
	shift_name = "" if cint(skip_shift) else (_get_open_shift_for_user() or "")
	shift_doc  = frappe.get_doc("Pharmacy Shift", shift_name) if shift_name else None

	# Resolve credit account (where the money came from)
	credit_account = (paid_from_account or "").strip() or _resolve_mop_account(
		mode_of_payment, company, shift_doc=shift_doc,
	)
	if not credit_account:
		frappe.throw(_(
			"Mode of Payment '{0}' has no account configured for company '{1}'. "
			"Open /pharmacy/payment-modes to map one."
		).format(mode_of_payment, company))

	# Approval threshold enforcement
	s = _settings()
	expense_threshold = flt(getattr(s, "expense_approval_threshold", 0) or 0)
	drawing_threshold = flt(getattr(s, "drawing_approval_threshold", 0) or 0)
	needs_pin = False
	if transaction_type == "Drawing":
		# Threshold == 0 → PIN required for every drawing (safer default)
		needs_pin = (drawing_threshold <= 0) or (amount > drawing_threshold)
	else:
		needs_pin = (expense_threshold > 0) and (amount > expense_threshold)

	approved_by = None
	if needs_pin:
		if not approver_user or not approver_pin:
			frappe.throw(_("Supervisor PIN approval required."))
		from pharmacy_pos.pharmacy_pos.api.supervisor import verify_supervisor_pin
		verify_supervisor_pin(
			approver=approver_user,
			pin=approver_pin,
			action=f"{transaction_type} Approval",
			shift=_get_open_shift_for_user() or "",
			context_amount=amount,
			notes=f"category: {category} — reason: {reason or '—'}",
		)
		approved_by = approver_user

	# Build the doc
	doc = frappe.new_doc("Pharmacy Expense")
	doc.transaction_type   = transaction_type
	doc.category           = category
	doc.expense_account    = debit_account
	doc.amount             = amount
	doc.mode_of_payment    = mode_of_payment
	doc.paid_from_account  = credit_account
	doc.company            = company
	doc.posted_date        = today()
	doc.shift              = shift_name or None
	doc.reason             = (reason or "").strip()
	doc.posted_by          = frappe.session.user
	doc.approved_by        = approved_by
	doc.status             = "Pending"
	doc.flags.ignore_permissions = True
	doc.insert()

	# Post the Journal Entry
	try:
		je_name = _post_expense_je(
			company=company,
			debit_account=debit_account,
			credit_account=credit_account,
			amount=amount,
			remark=(
				f"{transaction_type} [{category}] — {reason or '—'} "
				f"(by {frappe.session.user}"
				+ (f", shift {shift_name}" if shift_name else "")
				+ ")"
			),
		)
	except Exception as exc:
		frappe.db.rollback()
		frappe.log_error(title="Pharmacy Expense JE failed", message=str(exc))
		frappe.throw(_(f"Failed to post Journal Entry: {exc}"))

	doc.reload()
	doc.journal_entry = je_name
	doc.status        = "Posted"
	doc.flags.ignore_permissions = True
	doc.submit()

	# Keep expected closing cash accurate when a cash expense/drawing is
	# recorded against an open shift (GL already credited the till).
	if shift_doc and (mode_of_payment or "").strip().lower() == "cash":
		shift_doc.reload()
		if (shift_doc.shift_status or "") == "Open":
			from pharmacy_pos.pharmacy_pos.api.shift_ops import _recompute_expected_cash
			_recompute_expected_cash(shift_doc)

	frappe.db.commit()
	return _serialize(doc)


# --------------------------------------------------------------------------- #
# Void                                                                         #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def void_expense(name, void_reason=""):
	"""Reverse the posted Journal Entry and mark the doc Cancelled.
	Admin-only — matches ERPNext's cancel + recreate convention."""
	if not _can_void():
		frappe.throw(_("Only Pharmacy Manager / Owner can void an expense."))

	if not name or not frappe.db.exists("Pharmacy Expense", name):
		frappe.throw(_("Pharmacy Expense '{0}' not found.").format(name))

	doc = frappe.get_doc("Pharmacy Expense", name)
	if doc.status == "Cancelled":
		frappe.throw(_("This entry is already cancelled."))
	if doc.docstatus == 2:
		frappe.throw(_("This entry is already cancelled."))

	# Cancel the JE first — if that fails we don't want a half-voided doc.
	if doc.journal_entry and frappe.db.exists("Journal Entry", doc.journal_entry):
		je = frappe.get_doc("Journal Entry", doc.journal_entry)
		if je.docstatus == 1:
			je.flags.ignore_permissions = True
			je.cancel()

	doc.flags.ignore_permissions = True
	# cancel() needs a submitted doc; status update uses db_set after.
	if doc.docstatus == 1:
		doc.cancel()
	doc.db_set("status",       "Cancelled")
	doc.db_set("voided_on",    now_datetime())
	doc.db_set("voided_by",    frappe.session.user)
	doc.db_set("void_reason",  (void_reason or "").strip())

	# Voiding a shift-tied cash expense gives the drawer its money back —
	# recompute expected closing cash so the open shift's variance is right.
	if doc.shift and (doc.mode_of_payment or "").strip().lower() == "cash":
		shift_status = frappe.db.get_value("Pharmacy Shift", doc.shift, "shift_status")
		if shift_status == "Open":
			shift_doc = frappe.get_doc("Pharmacy Shift", doc.shift)
			from pharmacy_pos.pharmacy_pos.api.shift_ops import _recompute_expected_cash
			_recompute_expected_cash(shift_doc)

	frappe.db.commit()
	return {"ok": True, "name": doc.name}


# --------------------------------------------------------------------------- #
# List + stats                                                                 #
# --------------------------------------------------------------------------- #


_STATUS_OPTIONS = ("Pending", "Posted", "Cancelled")


def _apply_history_filters(filters):
	filters = filters or {}
	conds = ["1=1"]
	vals = {}
	ttype = (filters.get("transaction_type") or "").strip()
	if ttype in ("Expense", "Drawing"):
		conds.append("transaction_type = %(ttype)s")
		vals["ttype"] = ttype
	if filters.get("from_date"):
		conds.append("posted_date >= %(from_date)s")
		vals["from_date"] = filters["from_date"]
	if filters.get("to_date"):
		conds.append("posted_date <= %(to_date)s")
		vals["to_date"] = filters["to_date"]
	if filters.get("category"):
		conds.append("category = %(category)s")
		vals["category"] = filters["category"]
	if filters.get("status") in _STATUS_OPTIONS:
		conds.append("status = %(status)s")
		vals["status"] = filters["status"]
	if filters.get("posted_by"):
		conds.append("posted_by = %(posted_by)s")
		vals["posted_by"] = filters["posted_by"]
	if filters.get("shift"):
		conds.append("shift = %(shift)s")
		vals["shift"] = filters["shift"]
	return " AND ".join(conds), vals


@frappe.whitelist()
def list_expenses(
	transaction_type="",
	from_date="",
	to_date="",
	category="",
	status="",
	posted_by="",
	shift="",
	page=1,
	page_size=50,
):
	"""Paginated history for the /pharmacy/expenses dashboard."""
	page      = max(1, cint(page) or 1)
	page_size = min(max(1, cint(page_size) or 50), 200)
	offset    = (page - 1) * page_size

	where, vals = _apply_history_filters({
		"transaction_type": transaction_type, "from_date": from_date, "to_date": to_date,
		"category": category, "status": status, "posted_by": posted_by, "shift": shift,
	})

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Expense` WHERE {where}", vals,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT name, transaction_type, posted_date, category, expense_account,
		       amount, mode_of_payment, paid_from_account, reason, company,
		       shift, posted_by, approved_by, journal_entry, status,
		       voided_on, voided_by, void_reason, modified
		FROM `tabPharmacy Expense`
		WHERE {where}
		ORDER BY posted_date DESC, modified DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	for r in rows:
		r["posted_date"] = str(r["posted_date"]) if r.get("posted_date") else ""
		r["voided_on"]   = str(r["voided_on"])   if r.get("voided_on")   else ""
		r["modified"]    = str(r["modified"])    if r.get("modified")    else ""
		r["amount"]      = flt(r.get("amount", 0))
	return {
		"rows":      rows,
		"total":     int(total),
		"page":      page,
		"page_size": page_size,
		"pages":     max(1, -(-int(total) // page_size)),
	}


@frappe.whitelist()
def get_shift_expenses(shift_name=""):
	"""Expenses + drawings tied to a specific shift.

	Returns a list of rows plus roll-up totals used by the pos-session
	widget, the shift-detail modal and the Z-report. Cancelled rows are
	kept in ``rows`` (greyed-out on the UI) but excluded from totals so
	cash reconciliation math stays correct.
	"""
	if not shift_name:
		shift_name = _get_open_shift_for_user() or ""
	if not shift_name:
		return {
			"shift": "",
			"rows": [],
			"totals": {
				"expense_total":   0.0, "expense_count":   0,
				"drawing_total":   0.0, "drawing_count":   0,
				"cash_expense_total": 0.0, "cash_drawing_total": 0.0,
				"grand_total": 0.0,
			},
			"by_category": [],
		}

	rows = frappe.db.sql(
		"""SELECT name, transaction_type, posted_date, category, expense_account,
		          amount, mode_of_payment, paid_from_account, reason, status,
		          posted_by, approved_by, journal_entry, modified
		   FROM `tabPharmacy Expense`
		   WHERE shift = %(s)s
		   ORDER BY modified DESC""",
		{"s": shift_name}, as_dict=True,
	)
	for r in rows:
		r["posted_date"] = str(r["posted_date"]) if r.get("posted_date") else ""
		r["modified"]    = str(r["modified"])    if r.get("modified")    else ""
		r["amount"]      = flt(r.get("amount", 0))

	exp_total = dr_total = 0.0
	exp_count = dr_count = 0
	cash_exp = cash_dr = 0.0
	by_cat = {}
	for r in rows:
		if (r.get("status") or "") == "Cancelled":
			continue
		amt = flt(r.get("amount") or 0)
		is_cash = (r.get("mode_of_payment") or "").strip().lower() == "cash"
		if r.get("transaction_type") == "Drawing":
			dr_total += amt; dr_count += 1
			if is_cash: cash_dr += amt
		else:
			exp_total += amt; exp_count += 1
			if is_cash: cash_exp += amt
		key = (r.get("transaction_type") or "Expense", r.get("category") or "—")
		by_cat[key] = by_cat.get(key, 0.0) + amt

	by_category = [
		{"transaction_type": tt, "category": cat, "total": flt(v)}
		for (tt, cat), v in sorted(by_cat.items(), key=lambda kv: -kv[1])
	]

	return {
		"shift": shift_name,
		"rows": rows,
		"totals": {
			"expense_total":      flt(exp_total),
			"expense_count":      int(exp_count),
			"drawing_total":      flt(dr_total),
			"drawing_count":      int(dr_count),
			"cash_expense_total": flt(cash_exp),
			"cash_drawing_total": flt(cash_dr),
			"grand_total":        flt(exp_total + dr_total),
		},
		"by_category": by_category,
	}


@frappe.whitelist()
def get_expense_stats(transaction_type="", from_date="", to_date="", posted_by=""):
	"""Dashboard stats:
	    totals            — {today, this_month, last_month, period_total, period_count}
	    by_category[]     — [{category, total}]  (period range)
	    by_day[]          — [{day, total}]        (period range, posted-date buckets)
	Only non-cancelled rows count.
	"""
	base_where, base_vals = _apply_history_filters({
		"transaction_type": transaction_type, "posted_by": posted_by,
	})
	base_where = base_where + " AND status != 'Cancelled'"

	# Totals strip — always relative to "today"
	today_sql = "SELECT COALESCE(SUM(amount),0) FROM `tabPharmacy Expense` WHERE {w} AND posted_date = CURDATE()"
	this_month_sql = (
		"SELECT COALESCE(SUM(amount),0) FROM `tabPharmacy Expense` WHERE {w} "
		"AND YEAR(posted_date)=YEAR(CURDATE()) AND MONTH(posted_date)=MONTH(CURDATE())"
	)
	last_month_sql = (
		"SELECT COALESCE(SUM(amount),0) FROM `tabPharmacy Expense` WHERE {w} "
		"AND YEAR(posted_date)=YEAR(CURDATE() - INTERVAL 1 MONTH) "
		"AND MONTH(posted_date)=MONTH(CURDATE() - INTERVAL 1 MONTH)"
	)
	today_total      = frappe.db.sql(today_sql.format(w=base_where),      base_vals)[0][0] or 0
	this_month_total = frappe.db.sql(this_month_sql.format(w=base_where), base_vals)[0][0] or 0
	last_month_total = frappe.db.sql(last_month_sql.format(w=base_where), base_vals)[0][0] or 0

	# Period charts — use the date-range filter
	period_where, period_vals = _apply_history_filters({
		"transaction_type": transaction_type, "from_date": from_date,
		"to_date": to_date, "posted_by": posted_by,
	})
	period_where = period_where + " AND status != 'Cancelled'"

	period_total = frappe.db.sql(
		f"SELECT COALESCE(SUM(amount),0), COUNT(*) FROM `tabPharmacy Expense` WHERE {period_where}",
		period_vals,
	)[0]

	by_cat = frappe.db.sql(
		f"""
		SELECT category, COALESCE(SUM(amount), 0) AS total
		FROM `tabPharmacy Expense`
		WHERE {period_where}
		GROUP BY category
		ORDER BY total DESC
		LIMIT 20
		""",
		period_vals,
		as_dict=True,
	)
	by_day = frappe.db.sql(
		f"""
		SELECT DATE(posted_date) AS day, COALESCE(SUM(amount), 0) AS total
		FROM `tabPharmacy Expense`
		WHERE {period_where}
		GROUP BY DATE(posted_date)
		ORDER BY day ASC
		""",
		period_vals,
		as_dict=True,
	)
	for r in by_cat: r["total"] = flt(r["total"])
	for r in by_day:
		r["day"]   = str(r["day"])
		r["total"] = flt(r["total"])

	return {
		"totals": {
			"today":        flt(today_total),
			"this_month":   flt(this_month_total),
			"last_month":   flt(last_month_total),
			"period_total": flt(period_total[0] or 0),
			"period_count": int(period_total[1] or 0),
		},
		"by_category": by_cat,
		"by_day":      by_day,
	}


# --------------------------------------------------------------------------- #
# Account creation passthrough — thin wrapper on pos.create_account_for_company
# so the /pharmacy/expenses Settings tab can create an inline leaf account.
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def create_leaf_account(account_name, company, parent_account, root_type):
	"""Create an expense / equity leaf account under the given parent.
	``root_type`` determines the account_type we set on the new account."""
	_assert_can_manage_settings()
	account_name   = (account_name or "").strip()
	company        = (company or "").strip()
	parent_account = (parent_account or "").strip()
	root_type      = (root_type or "").strip()
	if not account_name or not company or not parent_account:
		frappe.throw(_("account_name, company and parent_account are required."))

	# Mirror pos.create_account_for_company behavior (which _check_mop_permission
	# gates on a different role). We've already asserted the admin role.
	abbr = frappe.db.get_value("Company", company, "abbr")
	full_name = f"{account_name} - {abbr}"
	if frappe.db.exists("Account", full_name):
		frappe.throw(_("Account '{0}' already exists").format(full_name))

	doc = frappe.new_doc("Account")
	doc.account_name   = account_name
	doc.company        = company
	doc.parent_account = parent_account
	doc.is_group       = 0
	if root_type == "Expense":
		doc.account_type = "Expense Account"
	# Equity accounts don't typically set account_type.
	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()
	return {"name": doc.name, "account_name": doc.account_name}


# --------------------------------------------------------------------------- #
# Journal Entry viewer                                                         #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def get_journal_entry(name):
	"""Return a read-only payload for the in-portal Journal Entry viewer.

	Cashier / Accountant roles may lack direct Journal Entry read permission,
	so we gate on either (a) the JE being referenced by a Pharmacy Expense the
	user can see, or (b) standard Journal Entry read permission.
	"""
	name = (name or "").strip()
	if not name:
		frappe.throw(_("Journal Entry name is required."))
	if not frappe.db.exists("Journal Entry", name):
		frappe.throw(_("Journal Entry {0} not found.").format(name))

	linked_expense = frappe.db.get_value("Pharmacy Expense", {"journal_entry": name}, "name")
	if not linked_expense and not frappe.has_permission("Journal Entry", "read"):
		frappe.throw(_("Not permitted to view this Journal Entry."))

	je = frappe.db.get_value(
		"Journal Entry", name,
		[
			"name", "voucher_type", "posting_date", "company", "cheque_no", "cheque_date",
			"user_remark", "remark", "mode_of_payment", "docstatus",
			"owner", "modified", "creation", "total_debit", "total_credit",
		],
		as_dict=True,
	) or {}

	rows = frappe.get_all(
		"Journal Entry Account",
		filters={"parent": name},
		fields=[
			"account", "party_type", "party",
			"debit_in_account_currency as debit",
			"credit_in_account_currency as credit",
			"against_account", "reference_type", "reference_name",
			"cost_center", "user_remark", "idx",
		],
		order_by="idx asc",
	)
	for r in rows:
		r["debit"]  = flt(r.get("debit")  or 0)
		r["credit"] = flt(r.get("credit") or 0)

	je["accounts"]        = rows
	je["docstatus_label"] = {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(cint(je.get("docstatus")), "Unknown")
	je["posting_date"]    = str(je.get("posting_date") or "")
	je["cheque_date"]     = str(je.get("cheque_date")  or "")
	je["modified"]        = str(je.get("modified")     or "")
	je["creation"]        = str(je.get("creation")     or "")
	je["total_debit"]     = flt(je.get("total_debit")  or 0)
	je["total_credit"]    = flt(je.get("total_credit") or 0)
	je["linked_expense"]  = linked_expense or ""
	return je


# --------------------------------------------------------------------------- #
# Serialization                                                                #
# --------------------------------------------------------------------------- #


def _serialize(doc):
	return {
		"name":              doc.name,
		"transaction_type":  doc.transaction_type,
		"posted_date":       str(doc.posted_date or ""),
		"category":          doc.category,
		"expense_account":   doc.expense_account,
		"amount":            flt(doc.amount),
		"mode_of_payment":   doc.mode_of_payment,
		"paid_from_account": doc.paid_from_account,
		"company":           doc.company,
		"shift":             doc.shift or "",
		"reason":            doc.reason or "",
		"posted_by":         doc.posted_by,
		"approved_by":       doc.approved_by or "",
		"journal_entry":     doc.journal_entry or "",
		"status":            doc.status,
	}
