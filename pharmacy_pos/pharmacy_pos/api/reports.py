import frappe
from frappe.utils import cint, flt, today, add_days


@frappe.whitelist()
def get_sales_report(date_from=None, date_to=None, group_by="day"):
	"""Daily/weekly/monthly sales aggregation for charts."""
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	if group_by == "month":
		date_expr = "DATE_FORMAT(posting_date, '%%Y-%%m')"
	else:
		date_expr = "posting_date"

	rows = frappe.db.sql(
		f"""
		SELECT {date_expr} AS period,
		       COUNT(*) AS order_count,
		       COALESCE(SUM(grand_total), 0) AS total_sales
		FROM `tabPharmacy Order`
		WHERE posting_date BETWEEN %(d1)s AND %(d2)s
		  AND workflow_state = 'Complete' AND docstatus < 2
		GROUP BY {date_expr}
		ORDER BY period ASC
		""",
		{"d1": date_from, "d2": date_to},
		as_dict=True,
	)
	return {"rows": rows, "date_from": date_from, "date_to": date_to}


@frappe.whitelist()
def get_top_medicines(date_from=None, date_to=None, limit=10):
	"""Top-selling medicines by quantity."""
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	rows = frappe.db.sql(
		"""
		SELECT oi.item_code, oi.item_name, oi.generic_name, oi.dosage_form,
		       SUM(oi.qty) AS total_qty,
		       SUM(oi.amount) AS total_amount
		FROM `tabPharmacy Order Item` oi
		INNER JOIN `tabPharmacy Order` o ON o.name = oi.parent
		WHERE o.posting_date BETWEEN %(d1)s AND %(d2)s
		  AND o.workflow_state = 'Complete' AND o.docstatus < 2
		GROUP BY oi.item_code, oi.item_name, oi.generic_name, oi.dosage_form
		ORDER BY total_qty DESC
		LIMIT %(lim)s
		""",
		{"d1": date_from, "d2": date_to, "lim": cint(limit)},
		as_dict=True,
	)
	return rows


@frappe.whitelist()
def get_payment_breakdown(date_from=None, date_to=None):
	"""Payment method split for pie chart."""
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	rows = frappe.db.sql(
		"""
		SELECT payment_method,
		       COUNT(*) AS order_count,
		       COALESCE(SUM(grand_total), 0) AS total_amount
		FROM `tabPharmacy Order`
		WHERE posting_date BETWEEN %(d1)s AND %(d2)s
		  AND workflow_state = 'Complete' AND docstatus < 2
		GROUP BY payment_method
		ORDER BY total_amount DESC
		""",
		{"d1": date_from, "d2": date_to},
		as_dict=True,
	)
	return rows


@frappe.whitelist()
def get_stock_report(warehouse="", page=1, page_size=30):
	"""Stock value report grouped by medicine."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	wh_cond = "AND b.warehouse = %(warehouse)s" if warehouse else ""
	vals = {"lim": page_size, "off": offset}
	if warehouse:
		vals["warehouse"] = warehouse

	try:
		frappe.db.sql("SELECT is_medicine FROM `tabItem` LIMIT 1")
		med_cond = "WHERE i.is_medicine = 1 AND i.disabled = 0"
	except Exception:
		med_cond = "WHERE i.disabled = 0"

	rows = frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name,
		       i.generic_name, i.dosage_form,
		       SUM(b.actual_qty) AS actual_qty,
		       SUM(b.actual_qty * b.valuation_rate) AS stock_value,
		       i.standard_rate AS selling_rate
		FROM `tabItem` i
		INNER JOIN `tabBin` b ON b.item_code = i.name
		{med_cond} {wh_cond}
		GROUP BY i.name
		ORDER BY stock_value DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		vals,
		as_dict=True,
	)
	return {"rows": rows, "page": page}


@frappe.whitelist()
def get_payment_breakdown_report(date_from=None, date_to=None):
	"""Full payment breakdown report with daily trend."""
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	summary = frappe.db.sql(
		"""SELECT payment_method, COUNT(*) AS order_count,
               COALESCE(SUM(grand_total), 0) AS total_amount,
               COALESCE(AVG(grand_total), 0) AS avg_amount
        FROM `tabPharmacy Order`
        WHERE posting_date BETWEEN %(d1)s AND %(d2)s
          AND workflow_state = 'Complete' AND docstatus < 2
        GROUP BY payment_method
        ORDER BY total_amount DESC""",
		{"d1": date_from, "d2": date_to},
		as_dict=True,
	)

	daily = frappe.db.sql(
		"""SELECT posting_date AS date, payment_method,
               COUNT(*) AS order_count,
               COALESCE(SUM(grand_total), 0) AS total_amount
        FROM `tabPharmacy Order`
        WHERE posting_date BETWEEN %(d1)s AND %(d2)s
          AND workflow_state = 'Complete' AND docstatus < 2
        GROUP BY posting_date, payment_method
        ORDER BY posting_date ASC""",
		{"d1": date_from, "d2": date_to},
		as_dict=True,
	)

	return {"summary": summary, "daily": daily, "date_from": date_from, "date_to": date_to}


@frappe.whitelist()
def get_expiry_report(days_ahead=90, page=1, page_size=30):
	"""Expiry report grouped by urgency."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	days_ahead = cint(days_ahead) or 90
	cutoff = add_days(today(), days_ahead)

	total = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabBatch`
        WHERE disabled = 0 AND expiry_date IS NOT NULL AND expiry_date <= %(cutoff)s""",
		{"cutoff": cutoff},
	)[0][0]

	rows = frappe.db.sql(
		"""SELECT bt.name AS batch_id, bt.item AS item_code,
               i.item_name, bt.expiry_date,
               DATEDIFF(bt.expiry_date, CURDATE()) AS days_left,
               COALESCE(SUM(b.actual_qty), 0) AS qty,
               CASE
                 WHEN bt.expiry_date < CURDATE() THEN 'expired'
                 WHEN DATEDIFF(bt.expiry_date, CURDATE()) <= 7 THEN 'critical'
                 WHEN DATEDIFF(bt.expiry_date, CURDATE()) <= 30 THEN 'warning'
                 ELSE 'ok'
               END AS urgency
        FROM `tabBatch` bt
        LEFT JOIN `tabItem` i ON i.name = bt.item
        LEFT JOIN `tabBin` b ON b.item_code = bt.item
        WHERE bt.disabled = 0 AND bt.expiry_date IS NOT NULL AND bt.expiry_date <= %(cutoff)s
        GROUP BY bt.name
        ORDER BY bt.expiry_date ASC
        LIMIT %(lim)s OFFSET %(off)s""",
		{"cutoff": cutoff, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"rows": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_batch_stock_report(warehouse="", search="", page=1, page_size=30):
	"""Batch-wise stock from Stock Ledger Entry, grouped by batch × warehouse."""
	page      = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset    = (page - 1) * page_size

	conditions = ["sle.is_cancelled = 0", "bt.disabled = 0", "sle.batch_no IS NOT NULL", "sle.batch_no != ''"]
	vals = {}

	if warehouse:
		conditions.append("sle.warehouse = %(warehouse)s")
		vals["warehouse"] = warehouse
	if search:
		conditions.append("(sle.item_code LIKE %(sq)s OR i.item_name LIKE %(sq)s OR bt.batch_id LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conditions)

	total = frappe.db.sql(
		f"""SELECT COUNT(DISTINCT CONCAT(sle.batch_no, '|', sle.warehouse))
		    FROM `tabStock Ledger Entry` sle
		    LEFT JOIN `tabBatch` bt ON bt.name = sle.batch_no
		    LEFT JOIN `tabItem` i ON i.name = sle.item_code
		    WHERE {where}""",
		vals,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT sle.item_code, i.item_name, sle.batch_no, bt.batch_id,
		       bt.expiry_date, bt.manufacturing_date, sle.warehouse,
		       SUM(sle.actual_qty) AS qty,
		       DATEDIFF(bt.expiry_date, CURDATE()) AS days_to_expiry
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabBatch` bt ON bt.name = sle.batch_no
		LEFT JOIN `tabItem` i ON i.name = sle.item_code
		WHERE {where}
		GROUP BY sle.batch_no, sle.warehouse
		HAVING SUM(sle.actual_qty) > 0
		ORDER BY bt.expiry_date IS NULL ASC, bt.expiry_date ASC, i.item_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	for r in rows:
		r["expiry_date"]        = str(r["expiry_date"]) if r.get("expiry_date") else ""
		r["manufacturing_date"] = str(r["manufacturing_date"]) if r.get("manufacturing_date") else ""
	return {"rows": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_batch_sales_report(date_from=None, date_to=None, page=1, page_size=30):
	"""Sales by batch — which batches were sold, quantities, revenue, and expiry."""
	page      = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset    = (page - 1) * page_size
	date_from = date_from or add_days(today(), -29)
	date_to   = date_to   or today()

	total = frappe.db.sql(
		"""SELECT COUNT(*)
		   FROM (
		     SELECT oi.batch_no
		     FROM `tabPharmacy Order Item` oi
		     INNER JOIN `tabPharmacy Order` o ON o.name = oi.parent
		     WHERE o.posting_date BETWEEN %(d1)s AND %(d2)s
		       AND o.workflow_state = 'Complete' AND o.docstatus < 2
		       AND oi.batch_no IS NOT NULL AND oi.batch_no != ''
		     GROUP BY oi.batch_no, oi.item_code
		   ) t""",
		{"d1": date_from, "d2": date_to},
	)[0][0]

	rows = frappe.db.sql(
		"""
		SELECT oi.batch_no, bt.batch_id, oi.item_code, oi.item_name,
		       bt.expiry_date,
		       SUM(oi.qty) AS total_qty, SUM(oi.amount) AS total_amount,
		       COUNT(DISTINCT o.name) AS order_count
		FROM `tabPharmacy Order Item` oi
		INNER JOIN `tabPharmacy Order` o ON o.name = oi.parent
		LEFT JOIN `tabBatch` bt ON bt.name = oi.batch_no
		WHERE o.posting_date BETWEEN %(d1)s AND %(d2)s
		  AND o.workflow_state = 'Complete' AND o.docstatus < 2
		  AND oi.batch_no IS NOT NULL AND oi.batch_no != ''
		GROUP BY oi.batch_no, oi.item_code
		ORDER BY total_qty DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{"d1": date_from, "d2": date_to, "lim": page_size, "off": offset},
		as_dict=True,
	)
	for r in rows:
		r["expiry_date"] = str(r["expiry_date"]) if r.get("expiry_date") else ""
	return {"rows": rows, "total": int(total), "page": page, "date_from": date_from, "date_to": date_to}


@frappe.whitelist()
def get_batch_purchase_report(date_from=None, date_to=None, page=1, page_size=30):
	"""Purchases by batch — which batches were received, quantities, supplier, and expiry."""
	page      = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset    = (page - 1) * page_size
	date_from = date_from or add_days(today(), -89)
	date_to   = date_to   or today()

	total = frappe.db.sql(
		"""SELECT COUNT(*)
		   FROM (
		     SELECT pri.batch_no
		     FROM `tabPurchase Receipt Item` pri
		     INNER JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
		     WHERE pr.posting_date BETWEEN %(d1)s AND %(d2)s
		       AND pr.docstatus = 1
		       AND pri.batch_no IS NOT NULL AND pri.batch_no != ''
		     GROUP BY pri.batch_no, pr.name
		   ) t""",
		{"d1": date_from, "d2": date_to},
	)[0][0]

	rows = frappe.db.sql(
		"""
		SELECT pri.batch_no, bt.batch_id, pri.item_code, pri.item_name,
		       bt.expiry_date, bt.manufacturing_date,
		       pr.supplier, pr.posting_date, pr.name AS receipt_name,
		       SUM(pri.qty) AS total_qty, SUM(pri.amount) AS total_amount
		FROM `tabPurchase Receipt Item` pri
		INNER JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
		LEFT JOIN `tabBatch` bt ON bt.name = pri.batch_no
		WHERE pr.posting_date BETWEEN %(d1)s AND %(d2)s
		  AND pr.docstatus = 1
		  AND pri.batch_no IS NOT NULL AND pri.batch_no != ''
		GROUP BY pri.batch_no, pr.name
		ORDER BY pr.posting_date DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{"d1": date_from, "d2": date_to, "lim": page_size, "off": offset},
		as_dict=True,
	)
	for r in rows:
		r["expiry_date"]        = str(r["expiry_date"]) if r.get("expiry_date") else ""
		r["manufacturing_date"] = str(r["manufacturing_date"]) if r.get("manufacturing_date") else ""
		r["posting_date"]       = str(r["posting_date"]) if r.get("posting_date") else ""
	return {"rows": rows, "total": int(total), "page": page, "date_from": date_from, "date_to": date_to}


@frappe.whitelist()
def get_purchase_report(date_from=None, date_to=None, supplier="", page=1, page_size=30):
	"""Purchase orders/receipts summary."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or add_days(today(), -29)
	date_to = date_to or today()

	conds = ["pi.posting_date BETWEEN %(d1)s AND %(d2)s", "pi.docstatus < 2"]
	vals = {"d1": date_from, "d2": date_to, "lim": page_size, "off": offset}
	if supplier:
		conds.append("pi.supplier = %(supplier)s")
		vals["supplier"] = supplier

	where = " AND ".join(conds)

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPurchase Invoice` pi WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""SELECT pi.name, pi.posting_date, pi.supplier,
               pi.grand_total, pi.outstanding_amount, pi.status
        FROM `tabPurchase Invoice` pi
        WHERE {where}
        ORDER BY pi.posting_date DESC
        LIMIT %(lim)s OFFSET %(off)s""",
		vals,
		as_dict=True,
	)
	return {"rows": rows, "total": int(total), "page": page, "date_from": date_from, "date_to": date_to}


@frappe.whitelist()
def get_low_stock_report(warehouse="", page=1, page_size=30):
	"""Items at or below reorder level."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	threshold = frappe.db.get_single_value("Pharmacy Settings", "low_stock_threshold") or 10

	try:
		# Try with custom ph_reorder_level field
		frappe.db.sql("SELECT ph_reorder_level FROM `tabItem` LIMIT 1")
		reorder_expr = "COALESCE(NULLIF(i.ph_reorder_level, 0), %(threshold)s)"
		has_reorder = True
	except Exception:
		reorder_expr = "%(threshold)s"
		has_reorder = False

	wh_cond = "AND b.warehouse = %(wh)s" if warehouse else ""
	vals = {"threshold": cint(threshold), "lim": page_size, "off": offset}
	if warehouse:
		vals["wh"] = warehouse

	try:
		rows = frappe.db.sql(
			f"""SELECT i.name AS item_code, i.item_name,
                   i.generic_name, i.dosage_form,
                   COALESCE(i.ph_reorder_level, 0) AS reorder_level,
                   SUM(b.actual_qty) AS actual_qty,
                   {reorder_expr} AS threshold
            FROM `tabItem` i
            INNER JOIN `tabBin` b ON b.item_code = i.name
            WHERE i.disabled = 0 AND i.is_medicine = 1
              AND b.actual_qty <= {reorder_expr} {wh_cond}
            GROUP BY i.name
            ORDER BY actual_qty ASC
            LIMIT %(lim)s OFFSET %(off)s""",
			vals,
			as_dict=True,
		)
		total = frappe.db.sql(
			f"""SELECT COUNT(DISTINCT i.name)
            FROM `tabItem` i
            INNER JOIN `tabBin` b ON b.item_code = i.name
            WHERE i.disabled = 0 AND i.is_medicine = 1
              AND b.actual_qty <= {reorder_expr} {wh_cond}""",
			vals,
		)[0][0]
	except Exception:
		rows = []
		total = 0

	return {"rows": rows, "total": int(total), "page": page}
