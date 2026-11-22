import frappe
from frappe import _
from frappe.utils import flt, today, cstr, getdate


def _check_pos_permission():
    allowed = {"Cashier", "Pharmacist", "Pharmacy Manager", "Pharmacy Owner", "System Manager"}
    if not allowed & set(frappe.get_roles()):
        frappe.throw(_("Permission denied"), frappe.PermissionError)


@frappe.whitelist()
def get_customer_outstanding(customer):
    """
    Return outstanding balance and unpaid invoices (oldest first).
    Includes both submitted Sales Invoices and open-session POS Invoices
    that have not yet been consolidated.
    """
    _check_pos_permission()

    if not frappe.db.exists("Customer", customer):
        frappe.throw(_("Customer not found: {0}").format(customer))

    # Submitted Sales Invoices with an outstanding balance
    sinv = frappe.db.sql(
        """
        SELECT name, posting_date, grand_total, outstanding_amount,
               COALESCE(customer_name, customer) AS customer_name,
               0 AS is_pos_invoice
        FROM `tabSales Invoice`
        WHERE customer = %(c)s
          AND docstatus = 1
          AND outstanding_amount > 0
        ORDER BY posting_date ASC, name ASC
        """,
        {"c": customer},
        as_dict=True,
    )

    # Submitted POS Invoices not yet consolidated into a Sales Invoice
    # (outstanding_amount > 0 means it was a credit sale we created)
    pinv = []
    if frappe.db.table_exists("POS Invoice"):
        pinv = frappe.db.sql(
            """
            SELECT name, posting_date, grand_total, outstanding_amount,
                   COALESCE(customer_name, customer) AS customer_name,
                   1 AS is_pos_invoice
            FROM `tabPOS Invoice`
            WHERE customer = %(c)s
              AND docstatus = 1
              AND outstanding_amount > 0
              AND IFNULL(consolidated_invoice, '') = ''
            ORDER BY posting_date ASC, name ASC
            """,
            {"c": customer},
            as_dict=True,
        )

    invoices = sinv + pinv
    invoices.sort(key=lambda x: (str(x.posting_date), x.name))

    return {
        "outstanding": sum(flt(inv.outstanding_amount) for inv in invoices),
        "invoices":    invoices,
    }


@frappe.whitelist()
def receive_payment(customer, amount, mode_of_payment, allocations, pos_profile, client_uuid,
                    reference_no=None, reference_date=None):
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
            {"remarks": f"PH_UUID:{client_uuid}", "docstatus": ["!=", 2]},
            "name",
        )
        if existing:
            return {"payment_entry": existing, "already_exists": True}

    amount = flt(amount)
    if amount <= 0:
        frappe.throw(_("Amount must be greater than zero"))
    if not frappe.db.exists("Customer", customer):
        frappe.throw(_("Customer not found"))
    if not frappe.db.exists("POS Profile", pos_profile):
        frappe.throw(_("POS Profile not found"))

    allocations = (
        frappe.parse_json(allocations)
        if isinstance(allocations, str)
        else (allocations or [])
    )

    profile = frappe.get_doc("POS Profile", pos_profile)
    company = profile.company
    cost_center = profile.cost_center or frappe.db.get_value("Company", company, "cost_center")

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

    pe = frappe.new_doc("Payment Entry")
    pe.payment_type    = "Receive"
    pe.party_type      = "Customer"
    pe.party           = customer
    pe.party_name      = frappe.db.get_value("Customer", customer, "customer_name") or customer
    pe.company         = company
    pe.posting_date    = today()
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
    pe.remarks = f"PH_UUID:{client_uuid}" if client_uuid else "Payment received via Pharmacy POS"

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
