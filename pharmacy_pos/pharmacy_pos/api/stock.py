import frappe
from frappe.utils import cint, flt, add_days, today


@frappe.whitelist()
def get_stock_overview(warehouse="", search="", page=1, page_size=20):
	"""Stock levels for all medicines across warehouses."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conditions = ["i.disabled = 0"]
	values = {}

	try:
		frappe.db.sql("SELECT 1 FROM `tabItem` WHERE is_medicine=1 LIMIT 1")
		conditions.append("i.is_medicine = 1")
		has_custom = True
	except Exception:
		has_custom = False

	if warehouse:
		conditions.append("b.warehouse = %(warehouse)s")
		values["warehouse"] = warehouse

	if search:
		if has_custom:
			conditions.append(
				"(i.item_name LIKE %(sq)s OR i.item_code LIKE %(sq)s "
				"OR COALESCE(i.generic_name,'') LIKE %(sq)s)"
			)
		else:
			conditions.append("(i.item_name LIKE %(sq)s OR i.item_code LIKE %(sq)s)")
		values["sq"] = f"%{search}%"

	where = " AND ".join(conditions)
	extra_cols = "i.generic_name, i.dosage_form," if has_custom else "NULL AS generic_name, NULL AS dosage_form,"

	total = frappe.db.sql(
		f"""SELECT COUNT(DISTINCT i.name)
		    FROM `tabItem` i
		    INNER JOIN `tabBin` b ON b.item_code = i.name
		    WHERE {where}""",
		values,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name, {extra_cols}
		       SUM(b.actual_qty) AS actual_qty,
		       SUM(b.reserved_qty) AS reserved_qty,
		       SUM(b.actual_qty - b.reserved_qty) AS available_qty,
		       i.stock_uom
		FROM `tabItem` i
		INNER JOIN `tabBin` b ON b.item_code = i.name
		WHERE {where}
		GROUP BY i.name, i.item_name, i.stock_uom
		ORDER BY i.item_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**values, "lim": page_size, "off": offset},
		as_dict=True,
	)

	return {"items": rows, "total": int(total), "page": page, "page_size": page_size}


@frappe.whitelist()
def get_warehouses():
	"""List active warehouses with stock totals."""
	rows = frappe.db.sql(
		"""
		SELECT w.name, w.warehouse_name, w.city,
		       COUNT(DISTINCT b.item_code) AS item_count,
		       COALESCE(SUM(b.actual_qty), 0) AS total_qty
		FROM `tabWarehouse` w
		LEFT JOIN `tabBin` b ON b.warehouse = w.name
		WHERE w.is_group = 0 AND w.disabled = 0
		GROUP BY w.name, w.warehouse_name, w.city
		ORDER BY w.warehouse_name ASC
		""",
		as_dict=True,
	)
	return rows


@frappe.whitelist()
def get_batch_expiry(warehouse="", days_ahead=90, search="", page=1, page_size=30):
	"""Batches sorted by expiry with colour-coded urgency."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	days_ahead = cint(days_ahead) or 90
	cutoff = add_days(today(), days_ahead)

	conditions = ["bt.disabled = 0", "bt.expiry_date IS NOT NULL", "bt.expiry_date <= %(cutoff)s"]
	values = {"cutoff": cutoff}

	if warehouse:
		conditions.append("b.warehouse = %(warehouse)s")
		values["warehouse"] = warehouse
		stock_join = "INNER JOIN `tabBin` b ON b.item_code = bt.item AND b.warehouse = %(warehouse)s"
		stock_col = "b.actual_qty AS qty"
	else:
		stock_join = "LEFT JOIN (SELECT item_code, SUM(actual_qty) AS aq FROM `tabBin` GROUP BY item_code) b ON b.item_code = bt.item"
		stock_col = "COALESCE(b.aq, 0) AS qty"

	if search:
		conditions.append(
			"(bt.item LIKE %(sq)s OR bt.name LIKE %(sq)s OR i.item_name LIKE %(sq)s)"
		)
		values["sq"] = f"%{search}%"

	where = " AND ".join(conditions)
	total = frappe.db.sql(
		f"""SELECT COUNT(*) FROM `tabBatch` bt
		    LEFT JOIN `tabItem` i ON i.name = bt.item
		    {stock_join}
		    WHERE {where}""",
		values,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT bt.name AS batch_id, bt.item AS item_code,
		       i.item_name, bt.expiry_date, bt.manufacturing_date,
		       {stock_col},
		       DATEDIFF(bt.expiry_date, CURDATE()) AS days_left
		FROM `tabBatch` bt
		LEFT JOIN `tabItem` i ON i.name = bt.item
		{stock_join}
		WHERE {where}
		ORDER BY bt.expiry_date ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**values, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"batches": rows, "total": int(total), "page": page}


@frappe.whitelist()
def update_batch_expiry(batch_id, expiry_date="", manufacturing_date=""):
    """Update expiry and/or manufacturing date on an existing batch."""
    batch = frappe.get_doc("Batch", batch_id)
    batch.expiry_date = expiry_date or None
    if manufacturing_date != "":
        batch.manufacturing_date = manufacturing_date or None
    batch.save(ignore_permissions=False)
    frappe.db.commit()
    return {
        "batch_id": batch.name,
        "expiry_date": str(batch.expiry_date) if batch.expiry_date else "",
        "manufacturing_date": str(batch.manufacturing_date) if batch.manufacturing_date else "",
    }


@frappe.whitelist()
def create_batch(item_code, expiry_date="", manufacturing_date="", batch_id=""):
    """Create a new Batch record for an item with an expiry date."""
    if not item_code:
        frappe.throw("Item code is required")
    if not frappe.db.exists("Item", item_code):
        frappe.throw(f"Item '{item_code}' not found")
    batch = frappe.new_doc("Batch")
    batch.item = item_code
    if expiry_date:
        batch.expiry_date = expiry_date
    if manufacturing_date:
        batch.manufacturing_date = manufacturing_date
    if batch_id:
        batch.batch_id = batch_id
    batch.insert(ignore_permissions=False)
    frappe.db.commit()
    return {
        "name": batch.name,
        "batch_id": batch.batch_id or batch.name,
        "expiry_date": str(batch.expiry_date) if batch.expiry_date else "",
        "manufacturing_date": str(batch.manufacturing_date) if batch.manufacturing_date else "",
    }


@frappe.whitelist()
def get_all_batches(search="", page=1, page_size=30):
    """All batches (not just near-expiry) for inventory management."""
    page = max(1, cint(page))
    page_size = min(max(1, cint(page_size)), 100)
    offset = (page - 1) * page_size

    conditions = ["bt.disabled = 0"]
    values = {}

    if search:
        conditions.append(
            "(bt.item LIKE %(sq)s OR bt.name LIKE %(sq)s OR i.item_name LIKE %(sq)s)"
        )
        values["sq"] = f"%{search}%"

    where = " AND ".join(conditions)
    total = frappe.db.sql(
        f"""SELECT COUNT(*) FROM `tabBatch` bt
            LEFT JOIN `tabItem` i ON i.name = bt.item
            WHERE {where}""",
        values,
    )[0][0]

    rows = frappe.db.sql(
        f"""
        SELECT bt.name AS batch_id, bt.item AS item_code,
               i.item_name, bt.expiry_date, bt.manufacturing_date,
               COALESCE(bt.batch_qty, 0) AS qty,
               DATEDIFF(bt.expiry_date, CURDATE()) AS days_left
        FROM `tabBatch` bt
        LEFT JOIN `tabItem` i ON i.name = bt.item
        WHERE {where}
        ORDER BY bt.expiry_date IS NULL, bt.expiry_date ASC, bt.modified DESC
        LIMIT %(lim)s OFFSET %(off)s
        """,
        {**values, "lim": page_size, "off": offset},
        as_dict=True,
    )
    return {"batches": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_item_batches(item_code, warehouse=""):
	"""Return in-stock batches for a batch-tracked item, sorted FEFO (nearest expiry first).

	Primary source: Stock Ledger Entries that reference a specific batch (accurate real-time qty).
	Fallback: tabBatch.batch_qty for batches that have stock but whose SLEs were created without
	a batch_no (can happen when has_batch_no was enabled after the item was already received).
	"""
	wh_cond = "AND sle.warehouse = %(warehouse)s" if warehouse else ""
	vals = {"item_code": item_code}
	if warehouse:
		vals["warehouse"] = warehouse

	rows = frappe.db.sql(
		f"""
		SELECT
			sle.batch_no,
			bt.batch_id,
			bt.expiry_date,
			bt.manufacturing_date,
			SUM(sle.actual_qty) AS qty
		FROM `tabStock Ledger Entry` sle
		INNER JOIN `tabBatch` bt ON bt.name = sle.batch_no
		WHERE sle.item_code = %(item_code)s
		  AND sle.is_cancelled = 0
		  AND bt.disabled = 0
		  {wh_cond}
		GROUP BY sle.batch_no, bt.batch_id, bt.expiry_date, bt.manufacturing_date
		HAVING SUM(sle.actual_qty) > 0
		ORDER BY bt.expiry_date IS NULL ASC, bt.expiry_date ASC
		""",
		vals,
		as_dict=True,
	)

	# Fallback: if no SLE-based batch stock found, check tabBatch.batch_qty.
	# This handles items whose stock was received before batch tracking was enabled —
	# their SLEs have batch_no = NULL so the join above finds nothing.
	if not rows:
		rows = frappe.db.sql(
			"""
			SELECT
				bt.name    AS batch_no,
				bt.batch_id,
				bt.expiry_date,
				bt.manufacturing_date,
				bt.batch_qty AS qty
			FROM `tabBatch` bt
			WHERE bt.item = %(item_code)s
			  AND bt.disabled = 0
			  AND bt.batch_qty > 0
			ORDER BY bt.expiry_date IS NULL ASC, bt.expiry_date ASC
			""",
			{"item_code": item_code},
			as_dict=True,
		)

	for r in rows:
		r["expiry_date"] = str(r["expiry_date"]) if r.get("expiry_date") else ""
		r["manufacturing_date"] = str(r["manufacturing_date"]) if r.get("manufacturing_date") else ""
		r["qty"] = flt(r.get("qty", 0))
	return rows


@frappe.whitelist()
def get_stock_transfers(page=1, page_size=20, search="", status="", from_date="", to_date=""):
	"""Recent stock transfers with optional search, status and date filters."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 50)
	offset = (page - 1) * page_size

	conditions = ["purpose = 'Material Transfer'", "docstatus < 2"]
	values = {}

	if search:
		conditions.append(
			"(name LIKE %(sq)s OR from_warehouse LIKE %(sq)s OR to_warehouse LIKE %(sq)s)"
		)
		values["sq"] = f"%{search}%"

	if status == "Draft":
		conditions.append("docstatus = 0")
	elif status == "Submitted":
		conditions.append("docstatus = 1")
	elif status == "Cancelled":
		conditions = [c for c in conditions if c != "docstatus < 2"]
		conditions.append("docstatus = 2")

	if from_date:
		conditions.append("posting_date >= %(from_date)s")
		values["from_date"] = from_date
	if to_date:
		conditions.append("posting_date <= %(to_date)s")
		values["to_date"] = to_date

	where = " AND ".join(conditions)

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabStock Entry` WHERE {where}", values
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT name, posting_date, from_warehouse, to_warehouse,
		       total_outgoing_value AS total_value, docstatus,
		       (SELECT COUNT(*) FROM `tabStock Entry Detail` WHERE parent=se.name) AS item_count
		FROM `tabStock Entry` se
		WHERE {where}
		ORDER BY posting_date DESC, creation DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**values, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"transfers": rows, "total": int(total)}


@frappe.whitelist()
def get_stock_transfer_detail(name):
	"""Full detail for a single stock transfer including line items."""
	se = frappe.get_doc("Stock Entry", name)
	if se.purpose != "Material Transfer":
		frappe.throw("Not a material transfer")
	return {
		"name": se.name,
		"posting_date": str(se.posting_date),
		"from_warehouse": se.from_warehouse,
		"to_warehouse": se.to_warehouse,
		"docstatus": se.docstatus,
		"remarks": se.remarks or "",
		"total_outgoing_value": flt(se.total_outgoing_value),
		"items": [
			{
				"item_code": d.item_code,
				"item_name": d.item_name,
				"qty": flt(d.qty),
				"uom": d.uom or "",
				"basic_rate": flt(d.basic_rate),
				"amount": flt(d.basic_amount),
			}
			for d in se.items
		],
	}


@frappe.whitelist()
def get_items_for_warehouse(warehouse, search=""):
	"""Items with available stock in a warehouse (for transfer item picker)."""
	conditions = ["b.warehouse = %(wh)s", "b.actual_qty > 0", "i.disabled = 0"]
	values = {"wh": warehouse}
	if search:
		conditions.append("(i.item_name LIKE %(sq)s OR i.item_code LIKE %(sq)s)")
		values["sq"] = f"%{search}%"
	where = " AND ".join(conditions)
	return frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name, i.stock_uom,
		       b.actual_qty,
		       GREATEST(b.actual_qty - b.reserved_qty, 0) AS available_qty
		FROM `tabItem` i
		INNER JOIN `tabBin` b ON b.item_code = i.name
		WHERE {where}
		ORDER BY i.item_name ASC
		LIMIT 50
		""",
		values,
		as_dict=True,
	)


@frappe.whitelist()
def create_stock_transfer(from_warehouse, to_warehouse, items, posting_date=None, remarks=""):
	"""Create a draft Material Transfer Stock Entry."""
	import json as _json
	if isinstance(items, str):
		items = _json.loads(items)
	if not items:
		frappe.throw("At least one item is required")

	se = frappe.new_doc("Stock Entry")
	se.purpose = "Material Transfer"
	se.stock_entry_type = "Material Transfer"
	se.from_warehouse = from_warehouse
	se.to_warehouse = to_warehouse
	se.posting_date = posting_date or today()
	if remarks:
		se.remarks = remarks

	for row in items:
		se.append("items", {
			"item_code": row["item_code"],
			"qty": flt(row["qty"]),
			"s_warehouse": from_warehouse,
			"t_warehouse": to_warehouse,
		})

	se.insert()
	frappe.db.commit()
	return {"name": se.name, "docstatus": se.docstatus}


@frappe.whitelist()
def update_stock_transfer(name, items):
	"""Update items on a draft Material Transfer."""
	import json as _json
	if isinstance(items, str):
		items = _json.loads(items)
	if not items:
		frappe.throw("At least one item is required")

	se = frappe.get_doc("Stock Entry", name)
	if se.purpose != "Material Transfer":
		frappe.throw("Not a material transfer")
	if se.docstatus != 0:
		frappe.throw("Only draft transfers can be edited")

	se.items = []
	for row in items:
		se.append("items", {
			"item_code": row["item_code"],
			"qty": flt(row["qty"]),
			"s_warehouse": se.from_warehouse,
			"t_warehouse": se.to_warehouse,
		})

	se.save()
	frappe.db.commit()
	return {"name": se.name, "docstatus": se.docstatus}


@frappe.whitelist()
def submit_stock_transfer(name):
	"""Submit a draft Material Transfer."""
	se = frappe.get_doc("Stock Entry", name)
	if se.purpose != "Material Transfer":
		frappe.throw("Not a material transfer")
	if se.docstatus != 0:
		frappe.throw("Only draft transfers can be submitted")
	se.submit()
	frappe.db.commit()
	return {"name": se.name, "docstatus": se.docstatus}


@frappe.whitelist()
def cancel_stock_transfer(name):
	"""Cancel a submitted Material Transfer."""
	se = frappe.get_doc("Stock Entry", name)
	if se.purpose != "Material Transfer":
		frappe.throw("Not a material transfer")
	if se.docstatus != 1:
		frappe.throw("Only submitted transfers can be cancelled")
	se.cancel()
	frappe.db.commit()
	return {"name": se.name, "docstatus": se.docstatus}


@frappe.whitelist()
def delete_stock_transfer(name):
	"""Delete a draft Material Transfer."""
	se = frappe.get_doc("Stock Entry", name)
	if se.purpose != "Material Transfer":
		frappe.throw("Not a material transfer")
	if se.docstatus != 0:
		frappe.throw("Only draft transfers can be deleted")
	frappe.delete_doc("Stock Entry", name)
	frappe.db.commit()
	return {"name": name}
