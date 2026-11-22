import frappe
from frappe import _
from frappe.utils import cint, flt, today, now_datetime


@frappe.whitelist()
def get_daily_summary(posting_date=None):
	"""Return sales totals and payment breakdown for a given date."""
	posting_date = posting_date or today()

	totals = frappe.db.sql(
		"""
		SELECT
		  COUNT(*) AS order_count,
		  COALESCE(SUM(grand_total), 0) AS total_sales,
		  payment_method,
		  COALESCE(SUM(grand_total), 0) AS method_total
		FROM `tabPharmacy Order`
		WHERE posting_date = %(d)s
		  AND workflow_state = 'Complete'
		  AND docstatus < 2
		GROUP BY payment_method
		""",
		{"d": posting_date},
		as_dict=True,
	)

	all_total = frappe.db.sql(
		"""
		SELECT COUNT(*) AS cnt, COALESCE(SUM(grand_total), 0) AS total
		FROM `tabPharmacy Order`
		WHERE posting_date = %(d)s AND workflow_state = 'Complete' AND docstatus < 2
		""",
		{"d": posting_date},
		as_dict=True,
	)
	r = all_total[0] if all_total else {}

	return {
		"posting_date":  posting_date,
		"order_count":   cint(r.get("cnt", 0)),
		"total_sales":   flt(r.get("total", 0)),
		"by_method":     totals,
	}


@frappe.whitelist()
def get_payment_history(date_from=None, date_to=None, payment_method="", page=1, page_size=20):
	"""List completed Pharmacy Orders filtered by date/method."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or today()
	date_to = date_to or today()

	conds = ["workflow_state='Complete'", "docstatus<2",
	         "posting_date BETWEEN %(d1)s AND %(d2)s"]
	vals = {"d1": date_from, "d2": date_to}

	if payment_method:
		conds.append("payment_method = %(pm)s")
		vals["pm"] = payment_method

	where = " AND ".join(conds)
	total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE {where}", vals)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT name, customer_name, posting_date, posting_time,
		       payment_method, grand_total, amount_paid, change_amount, cashier
		FROM `tabPharmacy Order`
		WHERE {where}
		ORDER BY posting_date DESC, posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"orders": rows, "total": int(total), "page": page}
