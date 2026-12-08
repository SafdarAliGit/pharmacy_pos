import frappe
from frappe import _
from frappe.utils import flt, today, cstr, cint


def _check_permission():
    allowed = {
        "Purchase Manager", "Store Manager", "Pharmacy Manager",
        "Pharmacy Owner", "System Manager", "Accountant",
    }
    if not allowed & set(frappe.get_roles()):
        frappe.throw(_("Permission denied"), frappe.PermissionError)


def _get_company():
    try:
        s = frappe.get_single("Pharmacy Settings")
        if s.company:
            return s.company
    except Exception:
        pass
    return frappe.db.get_single_value("Global Defaults", "default_company") or ""


@frappe.whitelist()
def get_outstanding_purchase_invoices(supplier, from_date=None, to_date=None):
    """Return submitted Purchase Invoices for a supplier that still have outstanding balance."""
    _check_permission()
    if not frappe.db.exists("Supplier", supplier):
        frappe.throw(_("Supplier not found: {0}").format(supplier))

    conds = ["pi.supplier = %(s)s", "pi.docstatus = 1", "pi.outstanding_amount > 0.001"]
    vals = {"s": supplier}
    if from_date:
        conds.append("pi.posting_date >= %(fd)s")
        vals["fd"] = from_date
    if to_date:
        conds.append("pi.posting_date <= %(td)s")
        vals["td"] = to_date

    rows = frappe.db.sql(
        f"""
        SELECT pi.name, pi.posting_date, pi.due_date,
               pi.bill_no, pi.grand_total,
               pi.outstanding_amount, pi.status
        FROM `tabPurchase Invoice` pi
        WHERE {' AND '.join(conds)}
        ORDER BY pi.posting_date ASC, pi.name ASC
        """,
        vals,
        as_dict=True,
    )
    total_outstanding = sum(flt(r.outstanding_amount) for r in rows)
    return {"invoices": rows, "total_outstanding": total_outstanding}


@frappe.whitelist()
def get_payment_modes():
    """Return all enabled Modes of Payment."""
    _check_permission()
    return frappe.db.sql(
        "SELECT name, type FROM `tabMode of Payment` WHERE name != 'Credit' ORDER BY name ASC",
        as_dict=True,
    )


@frappe.whitelist()
def get_suppliers_with_outstanding(search="", limit=200):
    """Suppliers who have outstanding balance on submitted Purchase Invoices.
    Used by the Pay Supplier pane to list clickable unpaid-supplier links.
    """
    _check_permission()
    limit = min(max(1, cint(limit) or 100), 1000)

    pi_rows = frappe.db.sql(
        """
        SELECT supplier, COALESCE(SUM(outstanding_amount), 0) AS outstanding,
               COUNT(*) AS inv_count
        FROM `tabPurchase Invoice`
        WHERE docstatus = 1 AND outstanding_amount > 0.001
        GROUP BY supplier
        """,
        as_dict=True,
    )
    if not pi_rows:
        return {"suppliers": []}

    agg = {r.supplier: {"outstanding": flt(r.outstanding), "inv_count": int(r.inv_count)} for r in pi_rows}

    suppliers = frappe.get_all(
        "Supplier",
        filters={"name": ["in", list(agg.keys())], "disabled": 0},
        fields=["name", "supplier_name", "mobile_no"],
    )

    if search:
        s = search.lower()
        suppliers = [
            sp for sp in suppliers
            if s in (sp.get("supplier_name") or "").lower()
            or s in (sp.get("name") or "").lower()
            or s in (sp.get("mobile_no") or "").lower()
        ]

    result = []
    for sp in suppliers:
        meta = agg.get(sp["name"])
        if not meta:
            continue
        result.append({
            "name":          sp["name"],
            "supplier_name": sp.get("supplier_name") or sp["name"],
            "mobile_no":     sp.get("mobile_no") or "",
            "outstanding":   flt(meta["outstanding"]),
            "inv_count":     int(meta["inv_count"]),
        })

    result.sort(key=lambda x: (-x["outstanding"], x["supplier_name"]))
    return {"suppliers": result[:limit]}


@frappe.whitelist()
def pay_supplier(supplier, invoices, amount, mode_of_payment,
                 posting_date=None, reference_no="", reference_date=None,
                 remarks="", client_uuid=""):
    """
    Create and submit a Payment Entry (payment_type=Pay) for the given supplier invoices.
    reference_no / reference_date are required for any mode_of_payment whose
    type is not Cash (Bank, cheque, card, wallet, etc.).
    client_uuid prevents double-submission.
    """
    _check_permission()

    client_uuid = cstr(client_uuid or "").strip()
    if client_uuid:
        existing = frappe.db.get_value(
            "Payment Entry",
            {"remarks": f"PH_UUID:{client_uuid}", "docstatus": ["!=", 2]},
            "name",
        )
        if existing:
            return {"payment_entry": existing, "already_exists": True}

    amount = flt(amount)
    if amount <= 0:
        frappe.throw(_("Amount must be greater than zero"))
    if not frappe.db.exists("Supplier", supplier):
        frappe.throw(_("Supplier not found"))

    invoices = (
        frappe.parse_json(invoices) if isinstance(invoices, str) else (invoices or [])
    )

    company = _get_company()
    if not company:
        frappe.throw(_("Company not configured in Pharmacy Settings"))

    # Cash / bank account from Mode of Payment
    paid_from = frappe.db.get_value(
        "Mode of Payment Account",
        {"parent": mode_of_payment, "company": company},
        "default_account",
    ) or frappe.db.get_value("Company", company, "default_cash_account")
    if not paid_from:
        frappe.throw(_("No account found for Mode of Payment: {0}").format(mode_of_payment))

    # Payable (Creditor) account
    payable_account = frappe.db.get_value(
        "Account",
        {"company": company, "account_type": "Payable", "is_group": 0},
        "name",
    ) or frappe.db.get_value("Company", company, "default_payable_account")
    if not payable_account:
        frappe.throw(_("No payable account configured for company {0}").format(company))

    pe = frappe.new_doc("Payment Entry")
    pe.payment_type    = "Pay"
    pe.party_type      = "Supplier"
    pe.party           = supplier
    pe.party_name      = (
        frappe.db.get_value("Supplier", supplier, "supplier_name") or supplier
    )
    # Reference No / Date are mandatory for any non-Cash mode of payment
    mop_type = frappe.db.get_value("Mode of Payment", mode_of_payment, "type") or ""
    if mop_type and mop_type != "Cash":
        if not cstr(reference_no).strip():
            frappe.throw(_("Reference No is mandatory for non-Cash payments"))
        if not reference_date:
            frappe.throw(_("Reference Date is mandatory for non-Cash payments"))

    pe.company         = company
    pe.posting_date    = posting_date or today()
    pe.paid_from       = paid_from        # cash/bank goes out
    pe.paid_to         = payable_account  # clears the payable
    pe.paid_amount     = amount
    pe.received_amount = amount
    pe.mode_of_payment = mode_of_payment
    if cstr(reference_no).strip():
        pe.reference_no   = cstr(reference_no).strip()
        pe.reference_date = reference_date or (posting_date or today())

    remark_parts = []
    if client_uuid:
        remark_parts.append(f"PH_UUID:{client_uuid}")
    if remarks:
        remark_parts.append(remarks)
    pe.remarks = " | ".join(remark_parts) if remark_parts else "Payment to supplier via Pharmacy POS"

    allocated_total = flt(0)
    for inv in invoices:
        inv_name     = cstr(inv.get("invoice") or inv.get("name") or "").strip()
        alloc_amount = flt(inv.get("amount") or inv.get("allocated_amount") or 0)
        if not inv_name or alloc_amount <= 0:
            continue
        pi = frappe.db.get_value(
            "Purchase Invoice", inv_name,
            ["supplier", "due_date", "grand_total", "outstanding_amount"],
            as_dict=True,
        )
        if not pi:
            frappe.throw(_("Invoice {0} not found").format(inv_name))
        if pi.supplier != supplier:
            frappe.throw(
                _("Invoice {0} does not belong to supplier {1}").format(inv_name, supplier)
            )
        actual = min(alloc_amount, flt(pi.outstanding_amount))
        if actual <= 0:
            continue
        pe.append("references", {
            "reference_doctype":  "Purchase Invoice",
            "reference_name":     inv_name,
            "due_date":           pi.due_date,
            "total_amount":       flt(pi.grand_total),
            "outstanding_amount": flt(pi.outstanding_amount),
            "allocated_amount":   actual,
        })
        allocated_total += actual

    pe.unallocated_amount = max(0, amount - allocated_total)

    pe.flags.ignore_permissions = True
    pe.insert()
    frappe.db.commit()
    pe.flags.ignore_permissions = True
    pe.submit()
    frappe.db.commit()

    remaining = flt(
        frappe.db.sql(
            """SELECT COALESCE(SUM(outstanding_amount), 0)
               FROM `tabPurchase Invoice`
               WHERE supplier = %(s)s AND docstatus = 1 AND outstanding_amount > 0""",
            {"s": supplier},
        )[0][0]
    )

    return {
        "payment_entry":      pe.name,
        "allocated_amount":   allocated_total,
        "unallocated_amount": pe.unallocated_amount,
        "remaining_balance":  remaining,
    }


@frappe.whitelist()
def get_supplier_payment_history(supplier="", from_date=None, to_date=None,
                                  search="", page=1, page_size=20):
    """Return submitted Payment Entries (type=Pay, party_type=Supplier)."""
    _check_permission()
    page      = max(1, cint(page))
    page_size = min(max(1, cint(page_size)), 100)
    offset    = (page - 1) * page_size

    conds = [
        "pe.payment_type = 'Pay'",
        "pe.party_type = 'Supplier'",
        "pe.docstatus = 1",
    ]
    vals = {}
    if supplier:
        conds.append("pe.party = %(sup)s")
        vals["sup"] = supplier
    if from_date:
        conds.append("pe.posting_date >= %(fd)s")
        vals["fd"] = from_date
    if to_date:
        conds.append("pe.posting_date <= %(td)s")
        vals["td"] = to_date
    if search:
        conds.append(
            "(pe.name LIKE %(sq)s OR pe.party_name LIKE %(sq)s OR pe.party LIKE %(sq)s)"
        )
        vals["sq"] = f"%{search}%"

    where  = " AND ".join(conds)
    total  = frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabPayment Entry` pe WHERE {where}", vals
    )[0][0]
    rows   = frappe.db.sql(
        f"""
        SELECT pe.name, pe.posting_date,
               pe.party        AS supplier,
               pe.party_name   AS supplier_name,
               pe.paid_amount,
               pe.mode_of_payment,
               pe.unallocated_amount,
               pe.remarks
        FROM `tabPayment Entry` pe
        WHERE {where}
        ORDER BY pe.posting_date DESC, pe.name DESC
        LIMIT %(lim)s OFFSET %(off)s
        """,
        {**vals, "lim": page_size, "off": offset},
        as_dict=True,
    )
    return {"payments": rows, "total": cint(total)}
