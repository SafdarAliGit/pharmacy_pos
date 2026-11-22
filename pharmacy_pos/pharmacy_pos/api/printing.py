import frappe
from frappe.utils import cint, flt, now


@frappe.whitelist()
def get_print_settings():
    """Return receipt printing configuration."""
    try:
        s = frappe.get_single("Pharmacy Settings")
        return {
            "enable_receipt_printing": bool(getattr(s, "enable_receipt_printing", False)),
            "receipt_header": getattr(s, "receipt_header", "") or "",
            "receipt_footer": getattr(s, "receipt_footer", "") or "",
            "receipt_width_mm": cint(getattr(s, "receipt_width_mm", 80)) or 80,
            "pharmacy_name": s.pharmacy_name or "Pharmacy POS",
            "currency_symbol": s.currency_symbol or "₨",
        }
    except Exception:
        return {
            "enable_receipt_printing": False,
            "receipt_header": "",
            "receipt_footer": "",
            "receipt_width_mm": 80,
            "pharmacy_name": "Pharmacy POS",
            "currency_symbol": "₨",
        }


@frappe.whitelist()
def save_print_settings(enable_receipt_printing, receipt_header="", receipt_footer="", receipt_width_mm=80):
    """Save receipt printing configuration to Pharmacy Settings."""
    roles = frappe.get_roles()
    if not any(r in roles for r in ("Pharmacy Owner", "System Manager")):
        frappe.throw("Only Pharmacy Owner can change print settings", frappe.PermissionError)

    s = frappe.get_single("Pharmacy Settings")
    s.enable_receipt_printing = cint(enable_receipt_printing)
    s.receipt_header = receipt_header or ""
    s.receipt_footer = receipt_footer or ""
    s.receipt_width_mm = cint(receipt_width_mm) or 80
    s.flags.ignore_permissions = True
    s.save()
    frappe.db.commit()
    return {"status": "ok"}


@frappe.whitelist()
def get_receipt_data(order_name):
    """Return structured receipt data for a Pharmacy Order."""
    order = frappe.get_doc("Pharmacy Order", order_name)
    settings = frappe.get_single("Pharmacy Settings")

    items = []
    for item in order.items:
        items.append({
            "item_name": item.item_name or item.item_code,
            "qty": flt(item.qty),
            "rate": flt(item.rate),
            "amount": flt(item.amount),
            "uom": item.uom or "",
        })

    return {
        "order_name": order.name,
        "posting_date": str(order.posting_date),
        "posting_time": str(order.posting_time or ""),
        "customer_name": order.customer_name or "Walk-in",
        "cashier": order.cashier or "",
        "payment_method": order.payment_method or "",
        "items": items,
        "net_total": flt(order.net_total),
        "grand_total": flt(order.grand_total),
        "paid_amount": flt(getattr(order, "paid_amount", order.grand_total)),
        "change_amount": flt(getattr(order, "change_amount", 0)),
        "pharmacy_name": settings.pharmacy_name or "Pharmacy POS",
        "receipt_header": getattr(settings, "receipt_header", "") or "",
        "receipt_footer": getattr(settings, "receipt_footer", "") or "",
        "receipt_width_mm": cint(getattr(settings, "receipt_width_mm", 80)) or 80,
        "currency_symbol": settings.currency_symbol or "₨",
    }
