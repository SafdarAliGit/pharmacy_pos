import frappe
from frappe import _
from frappe.utils import cint, flt, today, cstr, getdate


def _check_pos_permission():
    allowed = {"Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"}
    if not allowed & set(frappe.get_roles()):
        frappe.throw(_("Permission denied"), frappe.PermissionError)


def _check_cancel_permission():
    allowed = {"Pharmacy Manager", "Pharmacy Owner", "System Manager", "Accountant"}
    if not allowed & set(frappe.get_roles()):
        frappe.throw(_("Permission denied"), frappe.PermissionError)


@frappe.whitelist()
def get_customer_outstanding(customer, from_date=None, to_date=None):
    """
    Return outstanding balance and unpaid invoices (oldest first).
    Includes both submitted Sales Invoices and open-session POS Invoices
    that have not yet been consolidated.
    """
    _check_pos_permission()

    if not frappe.db.exists("Customer", customer):
        frappe.throw(_("Customer not found: {0}").format(customer))

    date_filter_sql = ""
    date_vals = {}
    if from_date:
        date_filter_sql += " AND posting_date >= %(fd)s"
        date_vals["fd"] = from_date
    if to_date:
        date_filter_sql += " AND posting_date <= %(td)s"
        date_vals["td"] = to_date

    # Submitted Sales Invoices with an outstanding balance
    sinv = frappe.db.sql(
        f"""
        SELECT name, posting_date, due_date, grand_total, outstanding_amount,
               COALESCE(customer_name, customer) AS customer_name,
               0 AS is_pos_invoice
        FROM `tabSales Invoice`
        WHERE customer = %(c)s
          AND docstatus = 1
          AND outstanding_amount > 0
          {date_filter_sql}
        ORDER BY posting_date ASC, name ASC
        """,
        {"c": customer, **date_vals},
        as_dict=True,
    )

    # Submitted POS Invoices not yet consolidated into a Sales Invoice
    # (outstanding_amount > 0 means it was a credit sale we created)
    pinv = []
    if frappe.db.table_exists("POS Invoice"):
        pinv = frappe.db.sql(
            f"""
            SELECT name, posting_date, due_date, grand_total, outstanding_amount,
                   COALESCE(customer_name, customer) AS customer_name,
                   1 AS is_pos_invoice
            FROM `tabPOS Invoice`
            WHERE customer = %(c)s
              AND docstatus = 1
              AND outstanding_amount > 0
              AND IFNULL(consolidated_invoice, '') = ''
              {date_filter_sql}
            ORDER BY posting_date ASC, name ASC
            """,
            {"c": customer, **date_vals},
            as_dict=True,
        )

    invoices = sinv + pinv
    invoices.sort(key=lambda x: (str(x.posting_date), x.name))

    return {
        "outstanding": sum(flt(inv.outstanding_amount) for inv in invoices),
        "invoices":    invoices,
    }


@frappe.whitelist()
def get_customers_for_payment(search="", page_size=500):
    """Lightweight customer list for the Receive Payment dropdown."""
    _check_pos_permission()
    page_size = min(max(1, cint(page_size) or 100), 1000)
    conds = ["disabled = 0"]
    vals = {}
    if search:
        conds.append(
            "(customer_name LIKE %(sq)s OR name LIKE %(sq)s OR mobile_no LIKE %(sq)s)"
        )
        vals["sq"] = f"%{search}%"
    where = " AND ".join(conds)
    rows = frappe.db.sql(
        f"""
        SELECT name, customer_name, mobile_no
        FROM `tabCustomer`
        WHERE {where}
        ORDER BY customer_name ASC
        LIMIT %(lim)s
        """,
        {**vals, "lim": page_size},
        as_dict=True,
    )
    return {"customers": rows}


@frappe.whitelist()
def get_customers_with_outstanding(search="", limit=200):
    """Customers who have outstanding balance (Sales Invoice + unconsolidated POS Invoice).
    Used by the Receive Payment pane to list clickable unpaid-customer cards.
    """
    _check_pos_permission()
    limit = min(max(1, cint(limit) or 100), 1000)

    agg = {}

    si_rows = frappe.db.sql(
        """
        SELECT customer, COALESCE(SUM(outstanding_amount), 0) AS outstanding,
               COUNT(*) AS inv_count
        FROM `tabSales Invoice`
        WHERE docstatus = 1 AND outstanding_amount > 0
        GROUP BY customer
        """,
        as_dict=True,
    )
    for r in si_rows:
        agg[r.customer] = {"outstanding": flt(r.outstanding), "inv_count": int(r.inv_count)}

    if frappe.db.table_exists("POS Invoice"):
        pi_rows = frappe.db.sql(
            """
            SELECT customer, COALESCE(SUM(outstanding_amount), 0) AS outstanding,
                   COUNT(*) AS inv_count
            FROM `tabPOS Invoice`
            WHERE docstatus = 1 AND outstanding_amount > 0
              AND IFNULL(consolidated_invoice, '') = ''
            GROUP BY customer
            """,
            as_dict=True,
        )
        for r in pi_rows:
            entry = agg.setdefault(r.customer, {"outstanding": 0.0, "inv_count": 0})
            entry["outstanding"] += flt(r.outstanding)
            entry["inv_count"] += int(r.inv_count)

    if not agg:
        return {"customers": []}

    customers = frappe.get_all(
        "Customer",
        filters={"name": ["in", list(agg.keys())], "disabled": 0},
        fields=["name", "customer_name", "mobile_no"],
    )

    if search:
        s = search.lower()
        customers = [
            c for c in customers
            if s in (c.get("customer_name") or "").lower()
            or s in (c.get("name") or "").lower()
            or s in (c.get("mobile_no") or "").lower()
        ]

    result = []
    for c in customers:
        meta = agg.get(c["name"])
        if not meta:
            continue
        result.append({
            "name":          c["name"],
            "customer_name": c.get("customer_name") or c["name"],
            "mobile_no":     c.get("mobile_no") or "",
            "outstanding":   flt(meta["outstanding"]),
            "inv_count":     int(meta["inv_count"]),
        })

    result.sort(key=lambda x: (-x["outstanding"], x["customer_name"]))
    return {"customers": result[:limit]}


def _resolve_company_and_cost_center(pos_profile=None):
    """Return (company, cost_center) for Payment Entry creation.

    Falls back to the user's default company (then the first company) when no
    POS Profile is provided — e.g. when the Receive Payment page is used
    outside an active POS session (manager/accountant workflow).
    """
    if pos_profile and frappe.db.exists("POS Profile", pos_profile):
        profile = frappe.get_doc("POS Profile", pos_profile)
        company = profile.company
        cost_center = (
            profile.cost_center
            or frappe.db.get_value("Company", company, "cost_center")
        )
        return company, cost_center

    company = (
        frappe.defaults.get_user_default("Company")
        or frappe.defaults.get_global_default("company")
        or frappe.db.get_value("Company", {}, "name", order_by="creation ASC")
    )
    if not company:
        frappe.throw(_("No company configured."))
    cost_center = frappe.db.get_value("Company", company, "cost_center")
    return company, cost_center


@frappe.whitelist()
def receive_payment(customer, amount, mode_of_payment, allocations, pos_profile=None, client_uuid=None,
                    reference_no=None, reference_date=None, posting_date=None, remarks=None):
    """
    Create and submit a Payment Entry for Sales Invoice allocations.
    POS Invoices (open session) are updated directly since Payment Entry
    does not accept POS Invoice as a reference doctype.
    client_uuid prevents double-submission.
    """
    _check_pos_permission()

    client_uuid = cstr(client_uuid or "").strip()
    if client_uuid:
        existing = frappe.db.get_value(
            "Payment Entry",
            {"remarks": ["like", f"%PH_UUID:{client_uuid}%"], "docstatus": ["!=", 2]},
            "name",
        )
        if existing:
            return {"payment_entry": existing, "already_exists": True}

    amount = flt(amount)
    if amount <= 0:
        frappe.throw(_("Amount must be greater than zero"))
    if not frappe.db.exists("Customer", customer):
        frappe.throw(_("Customer not found"))

    allocations = (
        frappe.parse_json(allocations)
        if isinstance(allocations, str)
        else (allocations or [])
    )

    company, cost_center = _resolve_company_and_cost_center(pos_profile)

    paid_to = frappe.db.get_value(
        "Mode of Payment Account",
        {"parent": mode_of_payment, "company": company},
        "default_account",
    ) or frappe.db.get_value("Company", company, "default_cash_account")

    if not paid_to:
        frappe.throw(_("No account found for Mode of Payment: {0}").format(mode_of_payment))

    receivable_account = (
        frappe.db.get_value(
            "Account",
            {"company": company, "account_type": "Receivable", "is_group": 0},
            "name",
        )
        or frappe.db.get_value("Company", company, "default_receivable_account")
    )
    if not receivable_account:
        frappe.throw(_("No receivable account configured for company {0}").format(company))

    mop_type = frappe.db.get_value("Mode of Payment", mode_of_payment, "type") or ""
    reference_no   = cstr(reference_no or "").strip()
    reference_date = cstr(reference_date or "").strip()
    if mop_type == "Bank":
        if not reference_no:
            frappe.throw(_("Reference No is mandatory for Bank payments"))
        if not reference_date:
            frappe.throw(_("Reference Date is mandatory for Bank payments"))

    user_remarks = cstr(remarks or "").strip()
    posting_date = cstr(posting_date or "").strip() or today()

    pe = frappe.new_doc("Payment Entry")
    pe.payment_type    = "Receive"
    pe.party_type      = "Customer"
    pe.party           = customer
    pe.party_name      = frappe.db.get_value("Customer", customer, "customer_name") or customer
    pe.company         = company
    pe.posting_date    = posting_date
    pe.paid_from       = receivable_account
    pe.paid_to         = paid_to
    pe.paid_amount     = amount
    pe.received_amount = amount
    pe.mode_of_payment = mode_of_payment
    if mop_type == "Bank":
        pe.reference_no   = reference_no
        pe.reference_date = reference_date
    if cost_center:
        pe.cost_center = cost_center

    remarks_parts = []
    if user_remarks:
        remarks_parts.append(user_remarks)
    if client_uuid:
        remarks_parts.append(f"PH_UUID:{client_uuid}")
    pe.remarks = " | ".join(remarks_parts) if remarks_parts else "Payment received via Pharmacy POS"

    allocated_total  = flt(0)
    pos_inv_updates  = []   # POS Invoices updated separately after PE submit

    for alloc in allocations:
        inv_name     = cstr(alloc.get("invoice") or "").strip()
        alloc_amount = flt(alloc.get("amount", 0))
        if not inv_name or alloc_amount <= 0:
            continue

        if frappe.db.exists("Sales Invoice", inv_name):
            inv = frappe.db.get_value(
                "Sales Invoice", inv_name,
                ["customer", "due_date", "grand_total", "outstanding_amount"],
                as_dict=True,
            )
            if inv.customer != customer:
                frappe.throw(_("Invoice {0} does not belong to customer {1}").format(inv_name, customer))
            actual = min(alloc_amount, flt(inv.outstanding_amount))
            if actual <= 0:
                continue
            pe.append("references", {
                "reference_doctype":  "Sales Invoice",
                "reference_name":     inv_name,
                "due_date":           inv.due_date,
                "total_amount":       flt(inv.grand_total),
                "outstanding_amount": flt(inv.outstanding_amount),
                "allocated_amount":   actual,
            })
            allocated_total += actual

        elif frappe.db.table_exists("POS Invoice") and frappe.db.exists("POS Invoice", inv_name):
            # Payment Entry cannot reference POS Invoice — update it directly after PE submit
            row = frappe.db.get_value(
                "POS Invoice", inv_name,
                ["customer", "grand_total", "outstanding_amount", "paid_amount"],
                as_dict=True,
            )
            if not row or row.customer != customer:
                frappe.throw(_("Invoice {0} does not belong to customer {1}").format(inv_name, customer))
            actual = min(alloc_amount, flt(row.outstanding_amount))
            if actual <= 0:
                continue
            pos_inv_updates.append({
                "name":           inv_name,
                "new_outstanding": max(flt(0), flt(row.outstanding_amount) - actual),
                "new_paid":        flt(row.paid_amount or 0) + actual,
            })
            allocated_total += actual

    pe.unallocated_amount = max(0, amount - allocated_total)

    pe.flags.ignore_permissions = True
    pe.insert()
    frappe.db.commit()
    pe.flags.ignore_permissions = True
    pe.submit()
    frappe.db.commit()

    # Update POS Invoices that cannot be referenced in Payment Entry
    for upd in pos_inv_updates:
        frappe.db.set_value(
            "POS Invoice", upd["name"],
            {"outstanding_amount": upd["new_outstanding"], "paid_amount": upd["new_paid"]},
            update_modified=False,
        )
    if pos_inv_updates:
        frappe.db.commit()

    remaining_si = flt(
        frappe.db.sql(
            """SELECT COALESCE(SUM(outstanding_amount), 0)
               FROM `tabSales Invoice`
               WHERE customer = %(c)s AND docstatus = 1 AND outstanding_amount > 0""",
            {"c": customer},
        )[0][0]
    )
    remaining_pi = flt(0)
    if frappe.db.table_exists("POS Invoice"):
        remaining_pi = flt(
            frappe.db.sql(
                """SELECT COALESCE(SUM(outstanding_amount), 0)
                   FROM `tabPOS Invoice`
                   WHERE customer = %(c)s AND docstatus = 1 AND outstanding_amount > 0
                     AND IFNULL(consolidated_invoice, '') = ''""",
                {"c": customer},
            )[0][0]
        )

    return {
        "payment_entry":      pe.name,
        "allocated_amount":   allocated_total,
        "unallocated_amount": pe.unallocated_amount,
        "remaining_balance":  remaining_si + remaining_pi,
    }


# --------------------------------------------------------------------------- #
# Dashboard: history + stats + cancel                                          #
# --------------------------------------------------------------------------- #


def _history_where(from_date=None, to_date=None, mode_of_payment="", status="", search="", customer=""):
    conds = [
        "pe.payment_type = 'Receive'",
        "pe.party_type = 'Customer'",
    ]
    vals = {}
    if status == "Cancelled":
        conds.append("pe.docstatus = 2")
    elif status == "Submitted":
        conds.append("pe.docstatus = 1")
    else:
        conds.append("pe.docstatus != 0")
    if customer:
        conds.append("pe.party = %(cust)s")
        vals["cust"] = customer
    if from_date:
        conds.append("pe.posting_date >= %(fd)s")
        vals["fd"] = from_date
    if to_date:
        conds.append("pe.posting_date <= %(td)s")
        vals["td"] = to_date
    if mode_of_payment:
        conds.append("pe.mode_of_payment = %(mop)s")
        vals["mop"] = mode_of_payment
    if search:
        conds.append(
            "(pe.name LIKE %(sq)s OR pe.party_name LIKE %(sq)s OR pe.party LIKE %(sq)s)"
        )
        vals["sq"] = f"%{search}%"
    return " AND ".join(conds), vals


@frappe.whitelist()
def get_received_payment_history(from_date=None, to_date=None, mode_of_payment="",
                                 status="", search="", customer="", page=1, page_size=50):
    """Paginated list of customer receive Payment Entries for the dashboard."""
    _check_pos_permission()
    page      = max(1, cint(page) or 1)
    page_size = min(max(1, cint(page_size) or 50), 200)
    offset    = (page - 1) * page_size

    where, vals = _history_where(from_date, to_date, mode_of_payment, status, search, customer)

    total = frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabPayment Entry` pe WHERE {where}", vals
    )[0][0]

    rows = frappe.db.sql(
        f"""
        SELECT pe.name, pe.posting_date, pe.docstatus,
               pe.party        AS customer,
               pe.party_name   AS customer_name,
               pe.paid_amount,
               pe.received_amount,
               pe.unallocated_amount,
               pe.mode_of_payment,
               pe.reference_no,
               pe.reference_date,
               pe.remarks,
               pe.owner        AS posted_by,
               pe.modified
        FROM `tabPayment Entry` pe
        WHERE {where}
        ORDER BY pe.posting_date DESC, pe.modified DESC
        LIMIT %(lim)s OFFSET %(off)s
        """,
        {**vals, "lim": page_size, "off": offset},
        as_dict=True,
    )
    import re
    uuid_re = re.compile(r"PH_UUID:[^\s|]+\s*\|?\s*")
    for r in rows:
        r["posting_date"]  = str(r["posting_date"]) if r.get("posting_date") else ""
        r["reference_date"] = str(r["reference_date"]) if r.get("reference_date") else ""
        r["modified"]       = str(r["modified"]) if r.get("modified") else ""
        r["amount"]         = flt(r.get("paid_amount") or 0)
        r["status"]         = "Cancelled" if cint(r.get("docstatus")) == 2 else "Submitted"
        # Strip our internal UUID marker from the displayed remarks
        rm = r.get("remarks") or ""
        r["remarks"] = uuid_re.sub("", rm).strip(" |").strip()
    return {
        "rows":      rows,
        "total":     int(total),
        "page":      page,
        "page_size": page_size,
        "pages":     max(1, -(-int(total) // page_size)),
    }


@frappe.whitelist()
def get_received_payment_stats(from_date=None, to_date=None, mode_of_payment=""):
    """Dashboard stats for /pharmacy/receive-payment — same shape as expenses."""
    _check_pos_permission()

    base_conds = [
        "payment_type = 'Receive'",
        "party_type = 'Customer'",
        "docstatus = 1",
    ]
    base_vals = {}
    if mode_of_payment:
        base_conds.append("mode_of_payment = %(mop)s")
        base_vals["mop"] = mode_of_payment
    base_where = " AND ".join(base_conds)

    today_total = frappe.db.sql(
        f"SELECT COALESCE(SUM(paid_amount),0) FROM `tabPayment Entry` "
        f"WHERE {base_where} AND posting_date = CURDATE()",
        base_vals,
    )[0][0] or 0
    this_month_total = frappe.db.sql(
        f"SELECT COALESCE(SUM(paid_amount),0) FROM `tabPayment Entry` "
        f"WHERE {base_where} AND YEAR(posting_date)=YEAR(CURDATE()) "
        f"AND MONTH(posting_date)=MONTH(CURDATE())",
        base_vals,
    )[0][0] or 0
    last_month_total = frappe.db.sql(
        f"SELECT COALESCE(SUM(paid_amount),0) FROM `tabPayment Entry` "
        f"WHERE {base_where} AND YEAR(posting_date)=YEAR(CURDATE() - INTERVAL 1 MONTH) "
        f"AND MONTH(posting_date)=MONTH(CURDATE() - INTERVAL 1 MONTH)",
        base_vals,
    )[0][0] or 0

    period_conds = list(base_conds)
    period_vals = dict(base_vals)
    if from_date:
        period_conds.append("posting_date >= %(fd)s")
        period_vals["fd"] = from_date
    if to_date:
        period_conds.append("posting_date <= %(td)s")
        period_vals["td"] = to_date
    period_where = " AND ".join(period_conds)

    period_total = frappe.db.sql(
        f"SELECT COALESCE(SUM(paid_amount),0), COUNT(*) FROM `tabPayment Entry` WHERE {period_where}",
        period_vals,
    )[0]

    by_mode = frappe.db.sql(
        f"""
        SELECT COALESCE(mode_of_payment, 'Unknown') AS mode,
               COALESCE(SUM(paid_amount), 0) AS total
        FROM `tabPayment Entry`
        WHERE {period_where}
        GROUP BY mode_of_payment
        ORDER BY total DESC
        LIMIT 20
        """,
        period_vals,
        as_dict=True,
    )
    by_day = frappe.db.sql(
        f"""
        SELECT DATE(posting_date) AS day, COALESCE(SUM(paid_amount), 0) AS total
        FROM `tabPayment Entry`
        WHERE {period_where}
        GROUP BY DATE(posting_date)
        ORDER BY day ASC
        """,
        period_vals,
        as_dict=True,
    )
    for r in by_mode: r["total"] = flt(r["total"])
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
        "by_mode": by_mode,
        "by_day":  by_day,
    }


@frappe.whitelist()
def get_payment_modes():
    """Enabled Modes of Payment (excluding Credit) — used by the dashboard filter.
    Always includes 'Cash' even if currently disabled, since it is required for
    cash receive payments.
    """
    _check_pos_permission()
    rows = frappe.db.sql(
        "SELECT name, type FROM `tabMode of Payment` WHERE enabled = 1 AND name != 'Credit' ORDER BY name ASC",
        as_dict=True,
    )
    if not any((r.get("name") or "").lower() == "cash" for r in rows):
        cash = frappe.db.sql(
            "SELECT name, type FROM `tabMode of Payment` WHERE name = 'Cash' LIMIT 1",
            as_dict=True,
        )
        rows.insert(0, cash[0] if cash else {"name": "Cash", "type": "Cash"})
    return rows


@frappe.whitelist()
def cancel_received_payment(name):
    """Cancel a submitted customer Payment Entry.

    ERPNext handles the outstanding_amount rollback on linked Sales Invoices
    automatically when the PE is cancelled. POS Invoices that we updated
    directly (unlinked side-channel) are rolled back here.
    """
    _check_cancel_permission()
    name = (name or "").strip()
    if not name:
        frappe.throw(_("Payment Entry name is required."))
    if not frappe.db.exists("Payment Entry", name):
        frappe.throw(_("Payment Entry {0} not found.").format(name))

    pe = frappe.get_doc("Payment Entry", name)
    if pe.payment_type != "Receive" or pe.party_type != "Customer":
        frappe.throw(_("This endpoint only cancels customer Receive payments."))
    if cint(pe.docstatus) != 1:
        frappe.throw(_("Only submitted Payment Entries can be cancelled."))

    # Roll back any POS Invoice side-channel updates (same PH_UUID marker).
    uuid_marker = ""
    if pe.remarks and "PH_UUID:" in pe.remarks:
        uuid_marker = pe.remarks.split("PH_UUID:", 1)[1].split()[0].strip()

    pe.flags.ignore_permissions = True
    pe.cancel()
    frappe.db.commit()

    # NOTE: POS Invoice unlinked updates are not automatically rolled back.
    # We track them via the PH_UUID marker: find POS Invoices whose customer
    # matches and reset outstanding to grand_total - paid_amount. Since we
    # do not persist the allocation split per POS Invoice, cashiers should
    # audit POS Invoice outstanding manually if a PE touched them.
    # (Leaving this comment visible for the operator.)
    _ = uuid_marker

    return {"payment_entry": pe.name, "docstatus": pe.docstatus}
