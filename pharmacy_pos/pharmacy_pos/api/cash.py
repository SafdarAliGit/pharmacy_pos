import frappe
from frappe.utils import cint, flt, now_datetime, today


@frappe.whitelist()
def get_active_shift():
    """Return the current user's open shift, if any."""
    shift = frappe.db.get_value(
        "Pharmacy Shift",
        {"cashier": frappe.session.user, "shift_status": "Open"},
        ["name", "opening_time", "opening_cash", "total_sales", "total_orders",
         "total_cash_sales", "expected_closing_cash"],
        as_dict=True,
    )
    if shift:
        return {"has_shift": True, "shift": shift}
    return {"has_shift": False, "shift": None}


@frappe.whitelist()
def open_shift(opening_cash=0):
    """Open a new cash shift for the current user."""
    existing = frappe.db.get_value(
        "Pharmacy Shift",
        {"cashier": frappe.session.user, "shift_status": "Open"},
        "name",
    )
    if existing:
        frappe.throw(f"You already have an open shift: {existing}")

    shift = frappe.new_doc("Pharmacy Shift")
    shift.cashier = frappe.session.user
    shift.cashier_name = frappe.db.get_value("User", frappe.session.user, "full_name") or frappe.session.user
    shift.shift_status = "Open"
    shift.opening_time = now_datetime()
    shift.opening_cash = flt(opening_cash)
    shift.total_sales = 0
    shift.total_cash_sales = 0
    shift.total_orders = 0
    shift.expected_closing_cash = flt(opening_cash)
    shift.flags.ignore_permissions = True
    shift.insert()
    frappe.db.commit()
    return {"name": shift.name, "opening_time": str(shift.opening_time)}


@frappe.whitelist()
def close_shift(actual_closing_cash=0, notes=""):
    """Close the current user's open shift."""
    shift_name = frappe.db.get_value(
        "Pharmacy Shift",
        {"cashier": frappe.session.user, "shift_status": "Open"},
        "name",
    )
    if not shift_name:
        frappe.throw("No open shift found")

    shift = frappe.get_doc("Pharmacy Shift", shift_name)
    _update_shift_totals(shift)
    shift.actual_closing_cash = flt(actual_closing_cash)
    shift.cash_variance = flt(actual_closing_cash) - flt(shift.expected_closing_cash)
    shift.closing_time = now_datetime()
    shift.shift_status = "Closed"
    if notes:
        shift.notes = notes
    shift.flags.ignore_permissions = True
    shift.save()
    frappe.db.commit()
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
            "opening_time": str(shift.opening_time or ""),
            "closing_time": str(shift.closing_time or ""),
            "opening_cash": flt(shift.opening_cash),
            "total_sales": flt(shift.total_sales),
            "total_cash_sales": flt(shift.total_cash_sales),
            "total_orders": cint(shift.total_orders),
            "expected_closing_cash": flt(shift.expected_closing_cash),
            "actual_closing_cash": flt(shift.actual_closing_cash),
            "cash_variance": flt(shift.cash_variance),
            "notes": shift.notes or "",
        },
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
               total_sales, total_orders, actual_closing_cash, cash_variance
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


def _update_shift_totals(shift):
    """Recalculate sales totals from completed orders on shift's date."""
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

    shift.total_orders = cint(row.get("cnt", 0))
    shift.total_sales = flt(row.get("total", 0))
    shift.total_cash_sales = flt(row.get("cash_total", 0))
    shift.expected_closing_cash = flt(shift.opening_cash) + flt(shift.total_cash_sales)
