import frappe


def get_context(context):
    # Already logged in — go straight to the app
    if frappe.session.user != "Guest":
        frappe.local.flags.redirect_location = "/pharmacy"
        raise frappe.Redirect

    context.no_cache = 1
    context.show_sidebar = False
    context.title = "Pharmacy POS — Login"

    try:
        s = frappe.get_single("Pharmacy Settings")
        context.pharmacy_name = s.pharmacy_name or "Pharmacy POS"
        context.tagline = s.tagline or "Your trusted pharmacy management system"
    except Exception:
        context.pharmacy_name = "Pharmacy POS"
        context.tagline = "Your trusted pharmacy management system"
