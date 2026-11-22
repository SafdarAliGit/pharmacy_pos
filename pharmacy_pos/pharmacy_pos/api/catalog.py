import frappe
from frappe.utils import cint


@frappe.whitelist()
def get_categories(search=""):
	"""Item groups (categories) with medicine counts."""
	conds = ["ig.is_group = 0"]
	vals = {}
	if search:
		conds.append("ig.name LIKE %(sq)s")
		vals["sq"] = f"%{search}%"
	where = " AND ".join(conds)

	try:
		rows = frappe.db.sql(
			f"""
			SELECT ig.name, ig.item_group_name, ig.parent_item_group,
			       COUNT(i.name) AS medicine_count
			FROM `tabItem Group` ig
			LEFT JOIN `tabItem` i
			  ON i.item_group = ig.name AND i.disabled = 0 AND i.is_medicine = 1
			WHERE {where}
			GROUP BY ig.name
			ORDER BY ig.item_group_name ASC
			""",
			vals,
			as_dict=True,
		)
	except Exception:
		rows = frappe.db.sql(
			f"""
			SELECT ig.name, ig.item_group_name, ig.parent_item_group,
			       COUNT(i.name) AS medicine_count
			FROM `tabItem Group` ig
			LEFT JOIN `tabItem` i ON i.item_group = ig.name AND i.disabled = 0
			WHERE {where}
			GROUP BY ig.name
			ORDER BY ig.item_group_name ASC
			""",
			vals,
			as_dict=True,
		)
	return rows


@frappe.whitelist()
def get_item_barcodes(search="", page=1, page_size=30):
	"""Items with their barcodes for label printing."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conds = ["i.disabled = 0"]
	vals = {}

	try:
		frappe.db.sql("SELECT 1 FROM `tabItem` WHERE is_medicine = 1 LIMIT 1")
		conds.append("i.is_medicine = 1")
		extra = "i.generic_name, i.dosage_form, i.strength,"
	except Exception:
		extra = "NULL AS generic_name, NULL AS dosage_form, NULL AS strength,"

	if search:
		conds.append(
			"(i.item_name LIKE %(sq)s OR i.name LIKE %(sq)s OR ib.barcode LIKE %(sq)s)"
		)
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"""SELECT COUNT(DISTINCT i.name)
		    FROM `tabItem` i
		    LEFT JOIN `tabItem Barcode` ib ON ib.parent = i.name
		    WHERE {where}""",
		vals,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name, {extra}
		       i.standard_rate,
		       GROUP_CONCAT(ib.barcode SEPARATOR '|') AS barcodes_raw,
		       GROUP_CONCAT(ib.barcode_type SEPARATOR '|') AS barcode_types_raw
		FROM `tabItem` i
		LEFT JOIN `tabItem Barcode` ib ON ib.parent = i.name
		WHERE {where}
		GROUP BY i.name
		ORDER BY i.item_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)

	# Split barcode strings into lists
	for row in rows:
		codes = (row.get("barcodes_raw") or "").split("|")
		types = (row.get("barcode_types_raw") or "").split("|")
		row["barcodes"] = [
			{"barcode": c, "barcode_type": t}
			for c, t in zip(codes, types) if c
		]
		row.pop("barcodes_raw", None)
		row.pop("barcode_types_raw", None)

	return {"items": rows, "total": int(total), "page": page}
