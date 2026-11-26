import frappe
from frappe import _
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
def get_batch_summary(warehouse=""):
	"""Aggregated counts for the Batch & Expiry page KPI tiles.

	Buckets by days-to-expiry: expired / ≤30d / ≤90d / future / no-expiry.
	Warehouse filter is optional — when supplied, only batches with qty in
	that warehouse are counted.
	"""
	warehouse_join = ""
	warehouse_where = ""
	values = {}
	if warehouse:
		warehouse_join = "INNER JOIN `tabBin` b ON b.item_code = bt.item AND b.warehouse = %(wh)s"
		warehouse_where = "AND b.actual_qty > 0"
		values["wh"] = warehouse

	rows = frappe.db.sql(
		f"""
		SELECT
		  COUNT(*) AS total,
		  SUM(CASE WHEN bt.expiry_date IS NULL THEN 1 ELSE 0 END) AS no_expiry,
		  SUM(CASE WHEN bt.expiry_date IS NOT NULL AND bt.expiry_date < CURDATE() THEN 1 ELSE 0 END) AS expired,
		  SUM(CASE WHEN bt.expiry_date IS NOT NULL AND bt.expiry_date >= CURDATE()
		            AND DATEDIFF(bt.expiry_date, CURDATE()) <= 30 THEN 1 ELSE 0 END) AS expiring_30,
		  SUM(CASE WHEN bt.expiry_date IS NOT NULL AND bt.expiry_date >= CURDATE()
		            AND DATEDIFF(bt.expiry_date, CURDATE()) > 30
		            AND DATEDIFF(bt.expiry_date, CURDATE()) <= 90 THEN 1 ELSE 0 END) AS expiring_90,
		  SUM(CASE WHEN bt.expiry_date IS NOT NULL AND DATEDIFF(bt.expiry_date, CURDATE()) > 90 THEN 1 ELSE 0 END) AS future_safe
		FROM `tabBatch` bt
		{warehouse_join}
		WHERE bt.disabled = 0 {warehouse_where}
		""",
		values, as_dict=True,
	)[0] or {}
	return {
		"total":        int(rows.get("total") or 0),
		"expired":      int(rows.get("expired") or 0),
		"expiring_30":  int(rows.get("expiring_30") or 0),
		"expiring_90":  int(rows.get("expiring_90") or 0),
		"future_safe":  int(rows.get("future_safe") or 0),
		"no_expiry":    int(rows.get("no_expiry") or 0),
	}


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


# ──────────────────────────────────────────────────────────────────────
#  Warehouse tree + stats + ledger + CRUD
#  Powers /pharmacy/warehouses (tree / cards / flat + detail + ledger).
# ──────────────────────────────────────────────────────────────────────

def _wh_subtree_stats(names):
	"""Batch stats for a list of warehouse names, aggregated across each
	node's subtree via lft/rgt.  Returns {name: stats_dict}."""
	if not names:
		return {}

	meta_rows = frappe.db.sql(
		"""SELECT name, warehouse_name, parent_warehouse, is_group, city,
		          warehouse_type, lft, rgt,
		          COALESCE(disabled, 0) AS disabled
		   FROM `tabWarehouse` WHERE name IN %(names)s""",
		{"names": tuple(names)}, as_dict=True,
	)
	meta = {r.name: r for r in meta_rows}

	direct_rows = frappe.db.sql(
		"""SELECT b.warehouse AS w,
		          COUNT(DISTINCT b.item_code) AS items,
		          COALESCE(SUM(b.actual_qty), 0)   AS qty,
		          COALESCE(SUM(b.stock_value), 0)  AS value
		   FROM `tabBin` b
		   WHERE b.warehouse IN %(names)s
		   GROUP BY b.warehouse""",
		{"names": tuple(names)}, as_dict=True,
	)
	direct = {r.w: r for r in direct_rows}

	child_rows = frappe.db.sql(
		"""SELECT parent_warehouse AS w, COUNT(*) AS cnt
		   FROM `tabWarehouse`
		   WHERE parent_warehouse IN %(names)s AND name != parent_warehouse
		   GROUP BY parent_warehouse""",
		{"names": tuple(names)}, as_dict=True,
	)
	children = {r.w: int(r.cnt) for r in child_rows}

	out = {}
	for name, m in meta.items():
		# Subtree sum via nested set (lft/rgt)
		if m.lft is None or m.rgt is None:
			d = direct.get(name) or {}
			out[name] = {
				"name":             m.name,
				"warehouse_name":   m.warehouse_name,
				"parent_warehouse": m.parent_warehouse or "",
				"is_group":         int(m.is_group or 0),
				"disabled":         int(m.disabled or 0),
				"city":             m.city or "",
				"warehouse_type":   m.warehouse_type or "",
				"children":         children.get(name, 0),
				"direct_items":     int(d.get("items") or 0),
				"total_items":      int(d.get("items") or 0),
				"stock_qty":        flt(d.get("qty")   or 0),
				"stock_value":      flt(d.get("value") or 0),
			}
			continue
		row = frappe.db.sql(
			"""SELECT COUNT(DISTINCT b.item_code) AS items,
			          COALESCE(SUM(b.actual_qty), 0)  AS qty,
			          COALESCE(SUM(b.stock_value), 0) AS value
			   FROM `tabWarehouse` w_sub
			   LEFT JOIN `tabBin` b ON b.warehouse = w_sub.name
			   WHERE w_sub.lft >= %(lft)s AND w_sub.rgt <= %(rgt)s""",
			{"lft": m.lft, "rgt": m.rgt}, as_dict=True,
		)
		r = row[0] if row else {}
		d = direct.get(name) or {}
		out[name] = {
			"name":             m.name,
			"warehouse_name":   m.warehouse_name,
			"parent_warehouse": m.parent_warehouse or "",
			"is_group":         int(m.is_group or 0),
			"disabled":         int(m.disabled or 0),
			"city":             m.city or "",
			"warehouse_type":   m.warehouse_type or "",
			"children":         children.get(name, 0),
			"direct_items":     int(d.get("items") or 0),
			"total_items":      int(r.get("items") or 0),
			"stock_qty":        flt(r.get("qty")   or 0),
			"stock_value":      flt(r.get("value") or 0),
		}
	return out


@frappe.whitelist()
def get_warehouse_tree(parent="", include_stats=1):
	"""Children of `parent`.  Blank parent returns true roots.  Each node
	includes subtree-aggregated stats for the tree-grid display."""
	include_stats = cint(include_stats)
	if not parent:
		rows = frappe.db.sql(
			"""SELECT name FROM `tabWarehouse`
			   WHERE (parent_warehouse IS NULL OR parent_warehouse = '' OR parent_warehouse = name)
			   ORDER BY warehouse_name ASC""",
			as_dict=True,
		)
	else:
		rows = frappe.db.sql(
			"""SELECT name FROM `tabWarehouse`
			   WHERE parent_warehouse = %(p)s AND name != %(p)s
			   ORDER BY warehouse_name ASC""",
			{"p": parent}, as_dict=True,
		)
	names = [r.name for r in rows]
	if not include_stats:
		return [{"name": n} for n in names]
	stats = _wh_subtree_stats(names) if names else {}
	return [stats[n] for n in names if n in stats]


@frappe.whitelist()
def get_warehouse_detail(name, item_search=""):
	"""Full warehouse detail: metadata, aggregated stats, breadcrumb path,
	and a sample of direct items (first 100, optionally filtered) with
	stock qty, value, and primary barcode for quick identification."""
	if not name or not frappe.db.exists("Warehouse", name):
		frappe.throw(_("Warehouse not found"))

	stats_map = _wh_subtree_stats([name])
	base = stats_map.get(name) or {}

	# Breadcrumb up to root
	path, cur, seen = [], name, set()
	while cur and cur not in seen:
		seen.add(cur)
		parent = frappe.db.get_value("Warehouse", cur, "parent_warehouse")
		path.append(cur)
		if not parent or parent == cur:
			break
		cur = parent
	path.reverse()

	# Direct items (Bin rows for this warehouse)
	conds = ["b.warehouse = %(w)s"]
	vals  = {"w": name}
	q = (item_search or "").strip()
	if q:
		conds.append(
			"(b.item_code LIKE %(q)s OR i.item_name LIKE %(q)s "
			"OR EXISTS (SELECT 1 FROM `tabItem Barcode` ib WHERE ib.parent = i.name AND ib.barcode LIKE %(q)s))"
		)
		vals["q"] = f"%{q}%"
	where = " AND ".join(conds)

	items = frappe.db.sql(
		f"""
		SELECT b.item_code, i.item_name, i.stock_uom,
		       COALESCE(i.has_batch_no, 0) AS has_batch_no,
		       COALESCE(i.safety_stock, 0) AS safety_stock,
		       b.actual_qty, b.reserved_qty, b.ordered_qty,
		       b.stock_value, COALESCE(b.valuation_rate, 0) AS valuation_rate,
		       (SELECT barcode FROM `tabItem Barcode` WHERE parent = i.name ORDER BY idx LIMIT 1) AS primary_barcode
		FROM `tabBin` b
		LEFT JOIN `tabItem` i ON i.name = b.item_code
		WHERE {where}
		ORDER BY i.item_name ASC
		LIMIT 100
		""",
		vals, as_dict=True,
	)

	return {
		**base,
		"breadcrumb":          path,
		"direct_items_sample": items,
		"item_search":         q,
	}


@frappe.whitelist()
def get_warehouse_ledger(warehouse, item_code="", from_date="", to_date="",
                          voucher_type="", page=1, page_size=100):
	"""Stock Ledger Entries for a warehouse (and descendants when the
	warehouse is a group) with optional item / voucher-type / date filters.

	Returns rows in chronological order with running qty + value columns so
	the UI can show the ledger exactly like ERPNext's Stock Ledger report.
	"""
	if not warehouse or not frappe.db.exists("Warehouse", warehouse):
		frappe.throw(_("Warehouse not found"))

	page      = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 500)
	offset    = (page - 1) * page_size

	# If `warehouse` is a group, include its descendants via lft/rgt
	meta = frappe.db.get_value("Warehouse", warehouse,
	                            ["is_group", "lft", "rgt"], as_dict=True)
	if meta and cint(meta.is_group) and meta.lft and meta.rgt:
		desc = frappe.db.sql(
			"""SELECT name FROM `tabWarehouse`
			   WHERE lft >= %(l)s AND rgt <= %(r)s""",
			{"l": meta.lft, "r": meta.rgt}, as_dict=True,
		)
		wh_list = [d.name for d in desc] or [warehouse]
	else:
		wh_list = [warehouse]

	conds = ["sle.docstatus = 1", "sle.warehouse IN %(whs)s", "sle.is_cancelled = 0"]
	vals  = {"whs": tuple(wh_list)}
	if item_code:
		conds.append("sle.item_code = %(c)s")
		vals["c"] = item_code
	if voucher_type:
		conds.append("sle.voucher_type = %(vt)s")
		vals["vt"] = voucher_type
	if from_date:
		conds.append("sle.posting_date >= %(fd)s")
		vals["fd"] = from_date
	if to_date:
		conds.append("sle.posting_date <= %(td)s")
		vals["td"] = to_date
	where = " AND ".join(conds)

	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabStock Ledger Entry` sle WHERE {where}",
		vals,
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT sle.name, sle.posting_date, sle.posting_time,
		       sle.item_code, i.item_name, i.stock_uom,
		       sle.warehouse, sle.batch_no, sle.voucher_type, sle.voucher_no,
		       sle.actual_qty, sle.qty_after_transaction,
		       sle.valuation_rate, sle.stock_value,
		       sle.incoming_rate, sle.outgoing_rate
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabItem` i ON i.name = sle.item_code
		WHERE {where}
		ORDER BY sle.posting_date DESC, sle.posting_time DESC, sle.creation DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)

	# Summary for the filtered range
	summary = frappe.db.sql(
		f"""
		SELECT
		  COALESCE(SUM(CASE WHEN sle.actual_qty > 0 THEN sle.actual_qty ELSE 0 END), 0) AS qty_in,
		  COALESCE(SUM(CASE WHEN sle.actual_qty < 0 THEN -sle.actual_qty ELSE 0 END), 0) AS qty_out,
		  COUNT(DISTINCT sle.voucher_no) AS vouchers
		FROM `tabStock Ledger Entry` sle WHERE {where}
		""",
		vals, as_dict=True,
	)
	s = summary[0] if summary else {}

	return {
		"entries":   rows,
		"total":     int(total),
		"page":      page,
		"page_size": page_size,
		"summary": {
			"qty_in":   flt(s.get("qty_in")   or 0),
			"qty_out":  flt(s.get("qty_out")  or 0),
			"vouchers": int(s.get("vouchers") or 0),
		},
		"warehouses_scoped": wh_list,
	}


@frappe.whitelist()
def get_warehouse_voucher_types(warehouse=""):
	"""Return the distinct voucher types posted into this warehouse — used
	to populate the ledger's filter dropdown."""
	if not warehouse:
		return []
	rows = frappe.db.sql(
		"""SELECT DISTINCT voucher_type FROM `tabStock Ledger Entry`
		   WHERE warehouse = %(w)s AND docstatus = 1 AND is_cancelled = 0
		   ORDER BY voucher_type""",
		{"w": warehouse},
	)
	return [r[0] for r in rows if r and r[0]]


@frappe.whitelist()
def create_warehouse(warehouse_name, parent_warehouse="", is_group=0,
                     warehouse_type="", city=""):
	"""Create a new Warehouse under the given parent group."""
	warehouse_name = (warehouse_name or "").strip()
	if not warehouse_name:
		frappe.throw(_("Warehouse name is required"))

	parent = (parent_warehouse or "").strip()
	if parent and not frappe.db.exists("Warehouse", parent):
		frappe.throw(_("Parent warehouse '{0}' does not exist").format(parent))

	doc = frappe.new_doc("Warehouse")
	doc.warehouse_name   = warehouse_name
	doc.parent_warehouse = parent or None
	doc.is_group         = cint(is_group)
	if warehouse_type:
		doc.warehouse_type = warehouse_type
	if city:
		doc.city = city
	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()
	return _wh_subtree_stats([doc.name]).get(doc.name) or {
		"name": doc.name, "warehouse_name": doc.warehouse_name,
		"parent_warehouse": doc.parent_warehouse or "",
		"is_group": int(doc.is_group or 0),
		"disabled": 0, "city": doc.city or "",
		"warehouse_type": doc.warehouse_type or "",
		"children": 0, "direct_items": 0, "total_items": 0,
		"stock_qty": 0, "stock_value": 0,
	}


@frappe.whitelist()
def update_warehouse(name, warehouse_name="", parent_warehouse=None,
                     is_group=None, disabled=None, warehouse_type=None, city=None):
	"""Rename / move / toggle / enable-disable a warehouse."""
	if not name or not frappe.db.exists("Warehouse", name):
		frappe.throw(_("Warehouse not found"))

	doc = frappe.get_doc("Warehouse", name)
	new_name = (warehouse_name or "").strip()
	if new_name and new_name != doc.warehouse_name:
		doc.warehouse_name = new_name
	if parent_warehouse is not None:
		np = (parent_warehouse or "").strip()
		if np and np == doc.name:
			frappe.throw(_("A warehouse cannot be its own parent"))
		if np and not frappe.db.exists("Warehouse", np):
			frappe.throw(_("Parent warehouse '{0}' does not exist").format(np))
		doc.parent_warehouse = np or None
	if is_group is not None:
		new_ig = cint(is_group)
		if doc.is_group and not new_ig:
			if frappe.db.exists("Warehouse", {"parent_warehouse": doc.name}):
				frappe.throw(_("Cannot convert — this warehouse still has children. Move them first."))
		doc.is_group = new_ig
	if disabled is not None:
		doc.disabled = cint(disabled)
	if warehouse_type is not None:
		doc.warehouse_type = warehouse_type or None
	if city is not None:
		doc.city = city or None

	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return _wh_subtree_stats([doc.name]).get(doc.name) or {}


@frappe.whitelist()
def delete_warehouse(name):
	"""Delete a warehouse only if empty (no children and no stock)."""
	if not name or not frappe.db.exists("Warehouse", name):
		frappe.throw(_("Warehouse not found"))
	if frappe.db.exists("Warehouse", {"parent_warehouse": name}):
		frappe.throw(_("Cannot delete — this warehouse has child warehouses. Move or delete them first."))
	# Any Bin with non-zero qty or any posted SLE blocks deletion
	has_qty = frappe.db.sql(
		"SELECT 1 FROM `tabBin` WHERE warehouse = %(w)s AND (actual_qty != 0 OR reserved_qty != 0) LIMIT 1",
		{"w": name},
	)
	if has_qty:
		frappe.throw(_("Cannot delete — this warehouse still has stock on hand."))
	has_sle = frappe.db.sql(
		"SELECT 1 FROM `tabStock Ledger Entry` WHERE warehouse = %(w)s AND docstatus = 1 AND is_cancelled = 0 LIMIT 1",
		{"w": name},
	)
	if has_sle:
		frappe.throw(_("Cannot delete — this warehouse has stock ledger entries. Mark it disabled instead."))

	# Also drop zero-qty Bin rows so the Warehouse delete passes cleanly
	frappe.db.sql("DELETE FROM `tabBin` WHERE warehouse = %(w)s", {"w": name})
	frappe.delete_doc("Warehouse", name, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	return {"name": name, "deleted": True}
