import frappe
from frappe.utils import cint, today, add_days


@frappe.whitelist()
def get_notification_counts():
    """Return badge counts for all notification categories."""
    counts = {}

    # Low-stock items
    try:
        threshold = frappe.db.get_single_value("Pharmacy Settings", "low_stock_threshold") or 10
        threshold = cint(threshold)
        low_stock = frappe.db.sql(
            """SELECT COUNT(DISTINCT i.name) AS cnt
            FROM `tabItem` i
            INNER JOIN `tabBin` b ON b.item_code = i.name
            WHERE i.disabled = 0 AND i.is_medicine = 1
              AND b.actual_qty <= %(threshold)s AND b.actual_qty >= 0""",
            {"threshold": threshold},
        )
        counts["low_stock"] = cint(low_stock[0][0]) if low_stock else 0
    except Exception:
        counts["low_stock"] = 0

    # Expiring batches
    try:
        days = frappe.db.get_single_value("Pharmacy Settings", "expiry_alert_days") or 30
        days = cint(days)
        cutoff = add_days(today(), days)
        expiring = frappe.db.sql(
            """SELECT COUNT(*) AS cnt FROM `tabBatch`
            WHERE disabled = 0 AND expiry_date IS NOT NULL
              AND expiry_date <= %(cutoff)s AND expiry_date >= CURDATE()""",
            {"cutoff": cutoff},
        )
        counts["expiring"] = cint(expiring[0][0]) if expiring else 0
    except Exception:
        counts["expiring"] = 0

    # Expired batches still in stock
    try:
        expired = frappe.db.sql(
            """SELECT COUNT(*) AS cnt FROM `tabBatch` bt
            INNER JOIN `tabBin` b ON b.item_code = bt.item
            WHERE bt.disabled = 0 AND bt.expiry_date < CURDATE()
              AND b.actual_qty > 0""",
        )
        counts["expired"] = cint(expired[0][0]) if expired else 0
    except Exception:
        counts["expired"] = 0

    # Pending pharmacy orders (Draft state)
    try:
        pending = frappe.db.count("Pharmacy Order", {"workflow_state": "Draft", "docstatus": 0})
        counts["pending_orders"] = cint(pending)
    except Exception:
        counts["pending_orders"] = 0

    counts["total"] = counts.get("low_stock", 0) + counts.get("expiring", 0) + counts.get("expired", 0)
    return counts


@frappe.whitelist()
def get_notifications(page=1, page_size=20):
    """Return structured notification items for the notification panel."""
    page = max(1, cint(page))
    page_size = min(max(1, cint(page_size)), 50)

    items = []

    # Expired batches
    try:
        expired = frappe.db.sql(
            """SELECT bt.name AS batch_id, bt.item AS item_code, i.item_name,
                   bt.expiry_date,
                   COALESCE(SUM(b.actual_qty), 0) AS qty
            FROM `tabBatch` bt
            LEFT JOIN `tabItem` i ON i.name = bt.item
            LEFT JOIN `tabBin` b ON b.item_code = bt.item
            WHERE bt.disabled = 0 AND bt.expiry_date < CURDATE()
              AND b.actual_qty > 0
            GROUP BY bt.name
            ORDER BY bt.expiry_date ASC
            LIMIT 10""",
            as_dict=True,
        )
        for row in expired:
            items.append({
                "type": "expired",
                "severity": "danger",
                "title": f"Expired: {row.item_name or row.item_code}",
                "message": f"Batch {row.batch_id} expired on {row.expiry_date} — {row.qty} units still in stock",
                "path": "/pharmacy/batches",
            })
    except Exception:
        pass

    # Expiring soon
    try:
        days = frappe.db.get_single_value("Pharmacy Settings", "expiry_alert_days") or 30
        cutoff = add_days(today(), cint(days))
        expiring = frappe.db.sql(
            """SELECT bt.name AS batch_id, bt.item AS item_code, i.item_name,
                   bt.expiry_date,
                   DATEDIFF(bt.expiry_date, CURDATE()) AS days_left
            FROM `tabBatch` bt
            LEFT JOIN `tabItem` i ON i.name = bt.item
            WHERE bt.disabled = 0 AND bt.expiry_date IS NOT NULL
              AND bt.expiry_date >= CURDATE() AND bt.expiry_date <= %(cutoff)s
            ORDER BY bt.expiry_date ASC
            LIMIT 10""",
            {"cutoff": cutoff},
            as_dict=True,
        )
        for row in expiring:
            items.append({
                "type": "expiring",
                "severity": "warning",
                "title": f"Expiring: {row.item_name or row.item_code}",
                "message": f"Batch {row.batch_id} expires in {row.days_left} day(s) — {row.expiry_date}",
                "path": "/pharmacy/batches",
            })
    except Exception:
        pass

    # Low stock
    try:
        threshold = frappe.db.get_single_value("Pharmacy Settings", "low_stock_threshold") or 10
        low_stock = frappe.db.sql(
            """SELECT i.name AS item_code, i.item_name,
                   SUM(b.actual_qty) AS actual_qty
            FROM `tabItem` i
            INNER JOIN `tabBin` b ON b.item_code = i.name
            WHERE i.disabled = 0 AND i.is_medicine = 1
              AND b.actual_qty <= %(threshold)s AND b.actual_qty >= 0
            GROUP BY i.name
            ORDER BY actual_qty ASC
            LIMIT 10""",
            {"threshold": cint(threshold)},
            as_dict=True,
        )
        for row in low_stock:
            items.append({
                "type": "low_stock",
                "severity": "info",
                "title": f"Low Stock: {row.item_name or row.item_code}",
                "message": f"Only {row.actual_qty} units remaining",
                "path": "/pharmacy/stock",
            })
    except Exception:
        pass

    offset = (page - 1) * page_size
    return {
        "notifications": items[offset: offset + page_size],
        "total": len(items),
    }
