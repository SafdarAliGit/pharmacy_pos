import frappe
from frappe import _
from frappe.utils import cint, flt, today, add_days, nowtime


def _get_company():
	try:
		s = frappe.get_single("Pharmacy Settings")
		if s.company:
			return s.company
	except Exception:
		pass
	return frappe.db.get_single_value("Global Defaults", "default_company") or ""


def _get_warehouse():
	try:
		s = frappe.get_single("Pharmacy Settings")
		if s.default_warehouse:
			return s.default_warehouse
	except Exception:
		pass
	return ""


def _get_buying_price_source():
	try:
		s = frappe.get_single("Pharmacy Settings")
		return getattr(s, 'buying_price_source', '') or 'Price List'
	except Exception:
		return 'Price List'


def _get_buying_price_list():
	"""Return the buying price list name, or '' when source is Standard Rate."""
	try:
		s = frappe.get_single("Pharmacy Settings")
		src = getattr(s, 'buying_price_source', '') or 'Price List'
		if src == 'Standard Rate':
			return ""
		pl = getattr(s, 'default_price_list', '') or ''
	except Exception:
		pl = ''
	if not pl:
		pl = frappe.db.get_value("Price List", {"buying": 1, "enabled": 1}, "name") or ""
	return pl or "Standard Buying"


@frappe.whitelist()
def get_suppliers(search="", page=1, page_size=20):
	"""List suppliers with basic info."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conds = ["s.disabled = 0"]
	vals = {}
	if search:
		conds.append("(s.supplier_name LIKE %(sq)s OR s.name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabSupplier` s WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT s.name, s.supplier_name, s.supplier_group, s.country,
		       s.supplier_type, s.default_currency,
		       (SELECT COUNT(*) FROM `tabPurchase Order` po
		        WHERE po.supplier = s.name AND po.docstatus = 1) AS po_count,
		       COALESCE((SELECT SUM(pi.outstanding_amount)
		        FROM `tabPurchase Invoice` pi
		        WHERE pi.supplier = s.name AND pi.docstatus = 1
		          AND pi.outstanding_amount > 0), 0) AS balance
		FROM `tabSupplier` s
		WHERE {where}
		ORDER BY s.supplier_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"suppliers": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_purchase_orders(search="", status="", from_date=None, to_date=None,
                        date_from=None, date_to=None, page=1, page_size=20):
	"""List Purchase Orders."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	# accept both param naming conventions
	date_from = date_from or from_date or add_days(today(), -89)
	date_to   = date_to   or to_date   or today()

	conds = ["po.docstatus < 2", "po.transaction_date BETWEEN %(d1)s AND %(d2)s"]
	vals = {"d1": date_from, "d2": date_to}

	if search:
		conds.append("(po.name LIKE %(sq)s OR po.supplier_name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"
	if status:
		conds.append("po.status = %(status)s")
		vals["status"] = status

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPurchase Order` po WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT po.name, po.supplier, po.supplier_name, po.transaction_date,
		       po.schedule_date, po.grand_total, po.currency, po.status,
		       po.docstatus,
		       (SELECT COUNT(*) FROM `tabPurchase Order Item` WHERE parent = po.name) AS item_count
		FROM `tabPurchase Order` po
		WHERE {where}
		ORDER BY po.transaction_date DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"orders": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_purchase_order_detail(name):
	"""Full detail of a Purchase Order with items and linked receipts."""
	po = frappe.get_doc("Purchase Order", name)
	items = frappe.db.sql(
		"""
		SELECT poi.name AS row_id, poi.item_code, poi.item_name, poi.qty,
		       poi.uom, poi.rate, poi.amount, poi.received_qty, poi.billed_amt,
		       poi.warehouse, poi.schedule_date,
		       COALESCE(i.has_batch_no, 0) AS has_batch_no
		FROM `tabPurchase Order Item` poi
		LEFT JOIN `tabItem` i ON i.name = poi.item_code
		WHERE poi.parent = %(name)s
		ORDER BY poi.idx
		""",
		{"name": name},
		as_dict=True,
	)
	receipts = frappe.db.sql(
		"""
		SELECT pr.name, pr.posting_date, pr.status, pr.grand_total, pr.docstatus,
		       (SELECT COUNT(*) FROM `tabPurchase Invoice Item` pii
		        JOIN `tabPurchase Invoice` pi ON pi.name = pii.parent
		        WHERE pii.purchase_receipt = pr.name AND pi.docstatus < 2) AS has_invoice
		FROM `tabPurchase Receipt` pr
		INNER JOIN `tabPurchase Receipt Item` pri ON pri.parent = pr.name
		WHERE pri.purchase_order = %(po)s AND pr.docstatus < 2
		GROUP BY pr.name
		ORDER BY pr.posting_date DESC
		""",
		{"po": name},
		as_dict=True,
	)
	return {
		"name": po.name,
		"supplier": po.supplier,
		"supplier_name": po.supplier_name,
		"transaction_date": str(po.transaction_date or ""),
		"schedule_date": str(po.schedule_date or ""),
		"status": po.status,
		"docstatus": po.docstatus,
		"grand_total": flt(po.grand_total),
		"currency": po.currency or "PKR",
		"terms": po.terms or "",
		"items": items,
		"receipts": receipts,
	}


@frappe.whitelist()
def get_purchase_receipts(search="", date_from=None, date_to=None, page=1, page_size=20):
	"""List Purchase Receipts (GRNs)."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or add_days(today(), -89)
	date_to = date_to or today()

	conds = ["pr.docstatus < 2", "pr.posting_date BETWEEN %(d1)s AND %(d2)s",
	         "pr.is_return = 0"]
	vals = {"d1": date_from, "d2": date_to}

	if search:
		conds.append("(pr.name LIKE %(sq)s OR pr.supplier_name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPurchase Receipt` pr WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT pr.name, pr.supplier, pr.supplier_name, pr.posting_date,
		       pr.grand_total, pr.currency, pr.status, pr.docstatus,
		       (SELECT COUNT(*) FROM `tabPurchase Receipt Item` WHERE parent = pr.name) AS item_count
		FROM `tabPurchase Receipt` pr
		WHERE {where}
		ORDER BY pr.posting_date DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"receipts": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_purchase_receipt_detail(name):
	"""Full detail of a Purchase Receipt with items and batch info."""
	pr = frappe.get_doc("Purchase Receipt", name)
	items = frappe.db.sql(
		"""
		SELECT pri.name AS row_id, pri.item_code, pri.item_name, pri.qty,
		       pri.received_qty, pri.uom, pri.rate, pri.amount,
		       pri.rejected_qty, pri.batch_no, pri.warehouse,
		       pri.purchase_order, pri.purchase_order_item,
		       COALESCE(i.has_batch_no, 0) AS has_batch_no
		FROM `tabPurchase Receipt Item` pri
		LEFT JOIN `tabItem` i ON i.name = pri.item_code
		WHERE pri.parent = %(name)s
		ORDER BY pri.idx
		""",
		{"name": name},
		as_dict=True,
	)
	linked_invoice = frappe.db.get_value(
		"Purchase Invoice Item",
		{"purchase_receipt": name, "docstatus": ["<", 2]},
		"parent",
	) or ""
	return {
		"name": pr.name,
		"supplier": pr.supplier,
		"supplier_name": pr.supplier_name,
		"posting_date": str(pr.posting_date or ""),
		"status": pr.status,
		"docstatus": pr.docstatus,
		"grand_total": flt(pr.grand_total),
		"currency": pr.currency or "PKR",
		"items": items,
		"linked_invoice": linked_invoice,
	}


@frappe.whitelist()
def create_supplier(supplier_name, supplier_group="", mobile_no="", email_id="", country=""):
	"""Create a new Supplier."""
	supplier_name = (supplier_name or "").strip()
	if not supplier_name:
		frappe.throw(_("Supplier name is required"))

	existing = frappe.db.get_value("Supplier", {"supplier_name": supplier_name}, "name")
	if existing:
		frappe.throw(_(f"Supplier '{supplier_name}' already exists"))

	doc = frappe.new_doc("Supplier")
	doc.supplier_name = supplier_name
	doc.supplier_group = supplier_group or (
		frappe.db.get_value("Supplier Group", {"is_group": 0}, "name") or "All Supplier Groups"
	)
	doc.mobile_no = (mobile_no or "").strip()
	doc.email_id = (email_id or "").strip()
	doc.country = country or ""
	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()
	return {"name": doc.name, "supplier_name": doc.supplier_name}


@frappe.whitelist()
def update_supplier(name, supplier_name, mobile_no="", email_id="", country=""):
	"""Update an existing Supplier."""
	supplier_name = (supplier_name or "").strip()
	if not supplier_name:
		frappe.throw(_("Supplier name is required"))

	doc = frappe.get_doc("Supplier", name)
	doc.supplier_name = supplier_name
	doc.mobile_no = (mobile_no or "").strip()
	doc.email_id = (email_id or "").strip()
	if country:
		doc.country = country
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "supplier_name": doc.supplier_name}


@frappe.whitelist()
def get_items_for_po(search="", supplier="", page=1, page_size=30):
	"""Return medicine items for the New PO item picker, with rates from buying price list and standard rate."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	buying_pl  = _get_buying_price_list()
	price_src  = _get_buying_price_source()

	conds = ["i.disabled = 0", "i.is_medicine = 1"]
	vals = {}
	if search:
		bc_sub = "EXISTS (SELECT 1 FROM `tabItem Barcode` ib WHERE ib.parent = i.name AND ib.barcode LIKE %(sq)s)"
		conds.append(f"(i.name LIKE %(sq)s OR i.item_name LIKE %(sq)s OR {bc_sub})")
		vals["sq"] = f"%{search}%"
	if supplier:
		conds.append("EXISTS (SELECT 1 FROM `tabItem Default` id WHERE id.parent = i.name AND id.default_supplier = %(sup)s)")
		vals["sup"] = supplier

	where = " AND ".join(conds)

	if buying_pl:
		pl_join = (
			"LEFT JOIN `tabItem Price` ip "
			"ON ip.item_code = i.name AND ip.price_list = %(buying_pl)s AND ip.buying = 1"
		)
		pl_col = "ip.price_list_rate,"
		vals["buying_pl"] = buying_pl
	else:
		pl_join = ""
		pl_col  = "NULL AS price_list_rate,"

	rows = frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name, i.stock_uom AS uom,
		       COALESCE(i.last_purchase_rate, 0) AS last_purchase_rate,
		       COALESCE(i.standard_rate, 0) AS standard_rate,
		       {pl_col}
		       (SELECT id.default_supplier FROM `tabItem Default` id WHERE id.parent = i.name LIMIT 1) AS default_supplier,
		       (SELECT SUM(b.actual_qty) FROM `tabBin` b WHERE b.item_code = i.name) AS actual_qty,
		       (SELECT barcode FROM `tabItem Barcode` WHERE parent = i.name ORDER BY idx LIMIT 1) AS barcode,
		       (SELECT GROUP_CONCAT(CONCAT(ucd.uom, ':', ucd.conversion_factor)
		                ORDER BY ucd.conversion_factor ASC SEPARATOR '|')
		        FROM `tabUOM Conversion Detail` ucd WHERE ucd.parent = i.name) AS uom_conversions
		FROM `tabItem` i
		{pl_join}
		WHERE {where}
		ORDER BY i.item_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	for r in rows:
		if price_src == 'Standard Rate':
			r['effective_rate'] = flt(r.get('standard_rate') or 0)
		else:
			pl_rate = r.get('price_list_rate')
			r['effective_rate'] = flt(pl_rate) if pl_rate is not None else flt(r.get('last_purchase_rate') or 0)
		raw = r.get("uom_conversions") or ""
		r["uom_conversions"] = [
			{"uom": p.split(":")[0], "conversion_factor": float(p.split(":")[1])}
			for p in raw.split("|") if ":" in p
		] if raw else []
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabItem` i WHERE {where}", vals
	)[0][0]
	return {"items": rows, "total": int(total), "price_source": price_src, "buying_price_list": buying_pl}


@frappe.whitelist()
def get_warehouses():
	"""Return all enabled warehouses for use in dropdowns."""
	rows = frappe.db.sql(
		"""SELECT name, warehouse_name, warehouse_type, is_group
		   FROM `tabWarehouse`
		   WHERE disabled = 0 AND is_group = 0
		   ORDER BY name ASC""",
		as_dict=True,
	)
	default = _get_warehouse()
	return {"warehouses": rows, "default": default}


@frappe.whitelist()
def create_purchase_order(supplier, items, delivery_date=None, notes="", warehouse=""):
	"""Create a draft Purchase Order following conventions."""
	items = frappe.parse_json(items) if isinstance(items, str) else items
	if not items:
		frappe.throw(_("At least one item is required"))
	if not supplier:
		frappe.throw(_("Supplier is required"))

	company = _get_company()
	if not company:
		frappe.throw(_("Company is not configured. Set it in Pharmacy Settings."))

	warehouse = warehouse or _get_warehouse()
	delivery_date = delivery_date or add_days(today(), 7)
	buying_price_list = _get_buying_price_list()

	doc = frappe.new_doc("Purchase Order")
	doc.supplier          = supplier
	doc.transaction_date  = today()
	doc.schedule_date     = delivery_date
	doc.company           = company
	doc.buying_price_list = buying_price_list
	doc.terms             = notes or ""

	for it in items:
		item_code = it.get("item_code")
		if not item_code:
			continue
		uom = it.get("uom") or frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"
		item_wh = it.get("warehouse") or warehouse
		doc.append("items", {
			"item_code":          item_code,
			"item_name":          it.get("item_name") or frappe.db.get_value("Item", item_code, "item_name") or item_code,
			"qty":                flt(it.get("qty", 1)),
			"uom":                uom,
			"stock_uom":          frappe.db.get_value("Item", item_code, "stock_uom") or uom,
			"conversion_factor":  flt(it.get("conversion_factor") or 1),
			"rate":               flt(it.get("rate") or it.get("last_purchase_rate") or 0),
			"schedule_date":      delivery_date,
			"warehouse":          item_wh,
		})

	doc.flags.ignore_permissions = True
	doc.flags.ignore_mandatory   = True
	doc.insert()
	frappe.db.commit()
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist()
def submit_purchase_order(name):
	"""Submit a draft Purchase Order."""
	doc = frappe.get_doc("Purchase Order", name)
	if doc.docstatus != 0:
		frappe.throw(_("Only draft Purchase Orders can be submitted"))
	doc.flags.ignore_permissions = True
	doc.submit()
	frappe.db.commit()
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist()
def cancel_purchase_order(name):
	"""Cancel a submitted Purchase Order."""
	doc = frappe.get_doc("Purchase Order", name)
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Purchase Orders can be cancelled"))
	doc.flags.ignore_permissions = True
	doc.cancel()
	frappe.db.commit()
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist()
def create_purchase_receipt_from_po(po_name, received_items=None):
	"""
	Create a draft Purchase Receipt from a submitted PO.
	`received_items` is a list of {row_id, qty} to allow partial receipt.
	If omitted, all un-received quantities are used.
	"""
	po = frappe.get_doc("Purchase Order", po_name)
	if po.docstatus != 1:
		frappe.throw(_("Purchase Order must be submitted before receiving"))

	if po.status == "Completed":
		frappe.throw(_("All items in this Purchase Order have already been received"))

	received_items = frappe.parse_json(received_items) if isinstance(received_items, str) else (received_items or [])
	qty_map = {r["row_id"]: flt(r["qty"]) for r in received_items} if received_items else {}

	warehouse = _get_warehouse()
	company   = _get_company() or po.company

	pr = frappe.new_doc("Purchase Receipt")
	pr.supplier          = po.supplier
	pr.company           = company
	pr.posting_date      = today()
	pr.posting_time      = nowtime()
	pr.purchase_type     = "Purchase Order"
	pr.currency          = po.currency
	pr.buying_price_list = po.buying_price_list or _get_buying_price_list()

	for item in po.items:
		pending = flt(item.qty) - flt(item.received_qty)
		if pending <= 0:
			continue
		qty = qty_map.get(item.name, pending)
		if qty <= 0:
			continue
		item_wh = item.warehouse or warehouse
		pr.append("items", {
			"item_code":           item.item_code,
			"item_name":           item.item_name,
			"qty":                 qty,
			"received_qty":        qty,
			"uom":                 item.uom,
			"stock_uom":           item.stock_uom or item.uom,
			"conversion_factor":   flt(item.conversion_factor) or 1,
			"rate":                flt(item.rate),
			"amount":              flt(item.rate) * qty,
			"warehouse":           item_wh,
			"purchase_order":      po.name,
			"purchase_order_item": item.name,
		})

	if not pr.items:
		frappe.throw(_("No pending items to receive"))

	pr.flags.ignore_permissions = True
	pr.flags.ignore_mandatory   = True
	pr.insert()
	frappe.db.commit()
	return {"name": pr.name, "status": pr.status}


@frappe.whitelist()
def receive_items_with_batches(po_name, received_items):
	"""
	Create and submit a Purchase Receipt from a PO with full batch support.

	received_items: JSON list of {
	  row_id,            # PO Item name
	  qty,               # total qty to receive for non-batch items
	  batches: [{        # for batch-tracked items; one entry per batch
	    batch_id,        # lot / batch number (auto-creates Batch if new)
	    expiry_date,
	    mfg_date,
	    qty
	  }]
	}
	For non-batch items omit or leave batches empty.
	Each batch entry creates a separate Purchase Receipt Item row so ERPNext
	posts individual Stock Ledger Entries per batch.
	"""
	po = frappe.get_doc("Purchase Order", po_name)
	if po.docstatus != 1:
		frappe.throw(_("Purchase Order must be submitted before receiving"))
	if po.status == "Completed":
		frappe.throw(_("All items in this Purchase Order have already been received"))

	received_items = frappe.parse_json(received_items) if isinstance(received_items, str) else (received_items or [])
	po_item_map = {it.name: it for it in po.items}
	warehouse  = _get_warehouse()
	company    = _get_company() or po.company

	pr = frappe.new_doc("Purchase Receipt")
	pr.supplier          = po.supplier
	pr.company           = company
	pr.posting_date      = today()
	pr.posting_time      = nowtime()
	pr.purchase_type     = "Purchase Order"
	pr.currency          = po.currency
	pr.buying_price_list = po.buying_price_list or _get_buying_price_list()

	for recv in received_items:
		row_id  = recv.get("row_id")
		po_item = po_item_map.get(row_id)
		if not po_item:
			continue

		item_wh    = po_item.warehouse or warehouse
		is_batched = bool(frappe.db.get_value("Item", po_item.item_code, "has_batch_no"))
		batches    = recv.get("batches") or []

		def _add_pr_line(qty, batch_name=""):
			if qty <= 0:
				return
			pr.append("items", {
				"item_code":           po_item.item_code,
				"item_name":           po_item.item_name,
				"qty":                 qty,
				"received_qty":        qty,
				"uom":                 po_item.uom,
				"stock_uom":           po_item.stock_uom or po_item.uom,
				"conversion_factor":   flt(po_item.conversion_factor) or 1,
				"rate":                flt(po_item.rate),
				"amount":              flt(po_item.rate) * qty,
				"warehouse":           item_wh,
				"batch_no":            batch_name,
				"purchase_order":      po.name,
				"purchase_order_item": po_item.name,
			})

		if is_batched and batches:
			for b in batches:
				b_qty = flt(b.get("qty", 0))
				if b_qty <= 0:
					continue
				batch_id    = (b.get("batch_id") or "").strip()
				expiry_date = (b.get("expiry_date") or "").strip()
				mfg_date    = (b.get("mfg_date") or "").strip()

				if not batch_id:
					frappe.throw(_("Batch ID is required for all batch entries of item {0}").format(po_item.item_code))

				existing = frappe.db.get_value("Batch", {"batch_id": batch_id, "item": po_item.item_code}, "name")
				if existing:
					batch_name = existing
				else:
					new_batch = frappe.new_doc("Batch")
					new_batch.item            = po_item.item_code
					new_batch.batch_id        = batch_id
					new_batch.expiry_date     = expiry_date or None
					new_batch.manufacturing_date = mfg_date or None
					new_batch.flags.ignore_permissions = True
					new_batch.insert()
					batch_name = new_batch.name

				_add_pr_line(b_qty, batch_name)
		else:
			total_qty = flt(recv.get("qty", 0))
			_add_pr_line(total_qty)

	if not pr.items:
		frappe.throw(_("No items to receive"))

	pr.flags.ignore_permissions = True
	pr.flags.ignore_mandatory   = True
	pr.insert()
	pr.flags.ignore_permissions = True
	pr.submit()
	frappe.db.commit()
	return {"name": pr.name, "status": pr.status}


@frappe.whitelist()
def submit_purchase_receipt(name):
	"""Submit a draft Purchase Receipt (updates stock ledger)."""
	pr = frappe.get_doc("Purchase Receipt", name)
	if pr.docstatus != 0:
		frappe.throw(_("Only draft Purchase Receipts can be submitted"))
	pr.flags.ignore_permissions = True
	pr.submit()
	frappe.db.commit()
	return {"name": pr.name, "status": pr.status}


@frappe.whitelist()
def finalize_purchase_receipt(pr_name, received_items):
	"""
	Update a draft Purchase Receipt with batch details per item, then submit it.

	received_items: JSON list of {
	  purchase_order_item,  # links back to the original PO item row
	  item_code,
	  qty,                  # for non-batch items
	  batches: [{           # for batch-tracked items
	    batch_id, expiry_date, mfg_date, qty
	  }]
	}
	Each batch entry creates a separate item row in the PR so ERPNext posts
	individual Stock Ledger Entries per batch.
	"""
	pr = frappe.get_doc("Purchase Receipt", pr_name)
	if pr.docstatus != 0:
		frappe.throw(_("Only draft Purchase Receipts can be finalized"))

	received_items = frappe.parse_json(received_items) if isinstance(received_items, str) else (received_items or [])

	# Build template map from existing draft items to preserve rate, warehouse, PO refs
	tpl_map = {}
	for it in pr.items:
		key = it.purchase_order_item or it.item_code
		if key not in tpl_map:
			tpl_map[key] = it

	pr.items = []
	warehouse = _get_warehouse()

	for recv in received_items:
		item_code = recv.get("item_code")
		po_item_key = recv.get("purchase_order_item") or item_code
		tpl = tpl_map.get(po_item_key) or tpl_map.get(item_code)
		if not tpl:
			continue

		is_batched = bool(frappe.db.get_value("Item", item_code, "has_batch_no"))
		batches = recv.get("batches") or []

		if is_batched and batches:
			for b in batches:
				b_qty = flt(b.get("qty", 0))
				if b_qty <= 0:
					continue
				batch_id = (b.get("batch_id") or "").strip()
				if not batch_id:
					frappe.throw(_("Batch ID is required for item {0}").format(item_code))
				existing = frappe.db.get_value("Batch", {"batch_id": batch_id, "item": item_code}, "name")
				if existing:
					batch_name = existing
				else:
					nb = frappe.new_doc("Batch")
					nb.item            = item_code
					nb.batch_id        = batch_id
					nb.expiry_date     = (b.get("expiry_date") or "").strip() or None
					nb.manufacturing_date = (b.get("mfg_date") or "").strip() or None
					nb.flags.ignore_permissions = True
					nb.insert()
					batch_name = nb.name
				pr.append("items", {
					"item_code":           tpl.item_code,
					"item_name":           tpl.item_name,
					"qty":                 b_qty,
					"received_qty":        b_qty,
					"uom":                 tpl.uom,
					"stock_uom":           tpl.stock_uom or tpl.uom,
					"conversion_factor":   flt(tpl.conversion_factor) or 1,
					"rate":                flt(tpl.rate),
					"amount":              flt(tpl.rate) * b_qty,
					"warehouse":           tpl.warehouse or warehouse,
					"batch_no":            batch_name,
					"purchase_order":      tpl.purchase_order or "",
					"purchase_order_item": tpl.purchase_order_item or "",
				})
		else:
			total_qty = flt(recv.get("qty", 0))
			if total_qty > 0:
				pr.append("items", {
					"item_code":           tpl.item_code,
					"item_name":           tpl.item_name,
					"qty":                 total_qty,
					"received_qty":        total_qty,
					"uom":                 tpl.uom,
					"stock_uom":           tpl.stock_uom or tpl.uom,
					"conversion_factor":   flt(tpl.conversion_factor) or 1,
					"rate":                flt(tpl.rate),
					"amount":              flt(tpl.rate) * total_qty,
					"warehouse":           tpl.warehouse or warehouse,
					"batch_no":            "",
					"purchase_order":      tpl.purchase_order or "",
					"purchase_order_item": tpl.purchase_order_item or "",
				})

	if not pr.items:
		frappe.throw(_("No items to receive"))

	pr.flags.ignore_permissions = True
	pr.flags.ignore_mandatory   = True
	pr.save()
	pr.flags.ignore_permissions = True
	pr.submit()
	frappe.db.commit()
	return {"name": pr.name, "status": pr.status}


@frappe.whitelist()
def get_low_stock_for_reorder(warehouse=""):
	"""
	Return low-stock items enriched with their default supplier, last purchase rate,
	and buying price list rate for creating reorder Purchase Orders.
	"""
	threshold  = frappe.db.get_single_value("Pharmacy Settings", "low_stock_threshold") or 10
	buying_pl  = _get_buying_price_list()
	price_src  = _get_buying_price_source()

	wh_cond = "AND b.warehouse = %(wh)s" if warehouse else ""
	vals = {"threshold": cint(threshold)}
	if warehouse:
		vals["wh"] = warehouse

	if buying_pl:
		pl_join = (
			"LEFT JOIN `tabItem Price` ip "
			"ON ip.item_code = i.name AND ip.price_list = %(buying_pl)s AND ip.buying = 1"
		)
		pl_col = "ip.price_list_rate,"
		vals["buying_pl"] = buying_pl
	else:
		pl_join = ""
		pl_col  = "NULL AS price_list_rate,"

	try:
		rows = frappe.db.sql(
			f"""
			SELECT i.name AS item_code, i.item_name,
			       i.stock_uom AS uom,
			       (SELECT id.default_supplier FROM `tabItem Default` id WHERE id.parent = i.name LIMIT 1) AS default_supplier,
			       COALESCE(i.last_purchase_rate, 0) AS last_purchase_rate,
			       COALESCE(i.standard_rate, 0) AS standard_rate,
			       {pl_col}
			       COALESCE(i.ph_reorder_level, %(threshold)s) AS reorder_level,
			       COALESCE(SUM(b.actual_qty), 0) AS actual_qty,
			       COALESCE(i.ph_reorder_qty, 0) AS reorder_qty
			FROM `tabItem` i
			{pl_join}
			LEFT JOIN `tabBin` b ON b.item_code = i.name {wh_cond}
			WHERE i.disabled = 0 AND i.is_medicine = 1
			GROUP BY i.name
			HAVING actual_qty <= COALESCE(i.ph_reorder_level, %(threshold)s)
			ORDER BY actual_qty ASC
			""",
			vals,
			as_dict=True,
		)
	except Exception:
		# Fallback if custom fields missing
		rows = frappe.db.sql(
			f"""
			SELECT i.name AS item_code, i.item_name,
			       i.stock_uom AS uom,
			       (SELECT id.default_supplier FROM `tabItem Default` id WHERE id.parent = i.name LIMIT 1) AS default_supplier,
			       COALESCE(i.last_purchase_rate, 0) AS last_purchase_rate,
			       COALESCE(i.standard_rate, 0) AS standard_rate,
			       NULL AS price_list_rate,
			       %(threshold)s AS reorder_level,
			       COALESCE(SUM(b.actual_qty), 0) AS actual_qty,
			       0 AS reorder_qty
			FROM `tabItem` i
			LEFT JOIN `tabBin` b ON b.item_code = i.name {wh_cond}
			WHERE i.disabled = 0 AND i.is_medicine = 1
			GROUP BY i.name
			HAVING actual_qty <= %(threshold)s
			ORDER BY actual_qty ASC
			""",
			vals,
			as_dict=True,
		)

	# Attach effective rate based on setting
	for r in rows:
		if price_src == 'Standard Rate':
			r['effective_rate'] = flt(r.get('standard_rate') or 0)
		else:
			pl_rate = r.get('price_list_rate')
			r['effective_rate'] = flt(pl_rate) if pl_rate is not None else flt(r.get('last_purchase_rate') or 0)

	# Group by supplier for display
	by_supplier = {}
	for r in rows:
		sup = r.get("default_supplier") or ""
		by_supplier.setdefault(sup, []).append(r)

	return {
		"items": rows,
		"total": len(rows),
		"price_source": price_src,
		"buying_price_list": buying_pl,
		"by_supplier": [
			{"supplier": sup or "(No default supplier)", "items": items}
			for sup, items in sorted(by_supplier.items(), key=lambda x: x[0] or "~")
		],
	}


@frappe.whitelist()
def create_orders_for_low_stock(orders_json):
	"""
	Create one Purchase Order per supplier for the given reorder items.
	`orders_json` is a list of {supplier, items: [{item_code, qty, rate, uom}]}.
	Items without a supplier are grouped under a placeholder (requires manual supplier selection).
	"""
	orders_data = frappe.parse_json(orders_json) if isinstance(orders_json, str) else orders_json
	if not orders_data:
		frappe.throw(_("No order data provided"))

	company  = _get_company()
	if not company:
		frappe.throw(_("Company is not configured. Set it in Pharmacy Settings."))

	warehouse         = _get_warehouse()
	buying_price_list = _get_buying_price_list()
	delivery_date     = add_days(today(), 7)

	created = []
	for order in orders_data:
		supplier = (order.get("supplier") or "").strip()
		if not supplier:
			continue
		if not frappe.db.exists("Supplier", supplier):
			frappe.throw(_(f"Supplier '{supplier}' does not exist"))

		items = order.get("items") or []
		if not items:
			continue

		po = frappe.new_doc("Purchase Order")
		po.supplier          = supplier
		po.transaction_date  = today()
		po.schedule_date     = delivery_date
		po.company           = company
		po.buying_price_list = buying_price_list

		for it in items:
			item_code = it.get("item_code")
			if not item_code:
				continue
			uom = it.get("uom") or frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"
			po.append("items", {
				"item_code":         item_code,
				"item_name":         it.get("item_name") or frappe.db.get_value("Item", item_code, "item_name") or item_code,
				"qty":               flt(it.get("qty", 1)),
				"uom":               uom,
				"stock_uom":         frappe.db.get_value("Item", item_code, "stock_uom") or uom,
				"conversion_factor": 1,
				"rate":              flt(it.get("rate") or 0),
				"schedule_date":     delivery_date,
				"warehouse":         warehouse,
			})

		po.flags.ignore_permissions = True
		po.insert()
		created.append({"name": po.name, "supplier": supplier, "item_count": len(po.items)})

	frappe.db.commit()
	return {"created": created, "count": len(created)}


@frappe.whitelist()
def get_purchase_invoices(search="", date_from=None, date_to=None, status="", page=1, page_size=20):
	"""List Purchase Invoices."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size
	date_from = date_from or add_days(today(), -89)
	date_to   = date_to   or today()

	conds = ["pi.docstatus < 2", "pi.posting_date BETWEEN %(d1)s AND %(d2)s",
	         "pi.is_return = 0"]
	vals = {"d1": date_from, "d2": date_to}

	if search:
		conds.append("(pi.name LIKE %(sq)s OR pi.supplier_name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"
	if status:
		conds.append("pi.status = %(status)s")
		vals["status"] = status

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPurchase Invoice` pi WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT pi.name, pi.supplier, pi.supplier_name, pi.posting_date,
		       pi.grand_total, pi.currency, pi.status, pi.docstatus,
		       COALESCE(pi.outstanding_amount, 0) AS outstanding_amount,
		       (SELECT COUNT(*) FROM `tabPurchase Invoice Item` WHERE parent = pi.name) AS item_count
		FROM `tabPurchase Invoice` pi
		WHERE {where}
		ORDER BY pi.posting_date DESC, pi.name DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"invoices": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_purchase_invoice_detail(name):
	"""Full detail of a Purchase Invoice with items and linked receipts."""
	pi = frappe.get_doc("Purchase Invoice", name)
	items = frappe.db.sql(
		"""
		SELECT pii.item_code, pii.item_name, pii.qty, pii.uom, pii.rate, pii.amount,
		       pii.batch_no, pii.purchase_receipt, pii.purchase_order
		FROM `tabPurchase Invoice Item` pii
		WHERE pii.parent = %(name)s
		ORDER BY pii.idx
		""",
		{"name": name},
		as_dict=True,
	)
	receipts = list({it.get("purchase_receipt") for it in items if it.get("purchase_receipt")})
	return {
		"name": pi.name,
		"supplier": pi.supplier,
		"supplier_name": pi.supplier_name,
		"posting_date": str(pi.posting_date or ""),
		"status": pi.status,
		"docstatus": pi.docstatus,
		"grand_total": flt(pi.grand_total),
		"outstanding_amount": flt(getattr(pi, "outstanding_amount", 0) or 0),
		"currency": pi.currency or "PKR",
		"items": items,
		"linked_receipts": receipts,
	}


@frappe.whitelist()
def create_purchase_invoice_from_pr(pr_name, items=None):
	"""
	Create a draft Purchase Invoice from a submitted Purchase Receipt.
	items: optional list of {item_code, qty, rate} to allow rate adjustments.
	"""
	pr = frappe.get_doc("Purchase Receipt", pr_name)
	if pr.docstatus != 1:
		frappe.throw(_("Purchase Receipt must be submitted before creating an invoice"))

	existing = frappe.db.sql("""
		SELECT pii.parent FROM `tabPurchase Invoice Item` pii
		JOIN `tabPurchase Invoice` pi ON pi.name = pii.parent
		WHERE pii.purchase_receipt = %(pr)s AND pi.docstatus < 2
		LIMIT 1
	""", {"pr": pr_name})
	if existing:
		frappe.throw(_(f"An invoice already exists for {pr_name}: {existing[0][0]}"))

	items = frappe.parse_json(items) if isinstance(items, str) else (items or [])
	rate_map = {}
	for it in items:
		if it.get("item_code"):
			rate_map[it["item_code"]] = {
				"rate": flt(it.get("rate") or 0),
				"qty":  flt(it.get("qty")  or 0),
			}

	company   = _get_company() or pr.company
	buying_pl = _get_buying_price_list()

	pi = frappe.new_doc("Purchase Invoice")
	pi.supplier          = pr.supplier
	pi.company           = company
	pi.posting_date      = today()
	pi.currency          = pr.currency
	pi.buying_price_list = pr.buying_price_list or buying_pl

	for pr_item in pr.items:
		override = rate_map.get(pr_item.item_code, {})
		rate = override.get("rate") or flt(pr_item.rate)
		qty  = override.get("qty")  or flt(pr_item.qty)
		if qty <= 0:
			continue
		pi.append("items", {
			"item_code":           pr_item.item_code,
			"item_name":           pr_item.item_name,
			"qty":                 qty,
			"uom":                 pr_item.uom,
			"stock_uom":           pr_item.stock_uom or pr_item.uom,
			"conversion_factor":   flt(pr_item.conversion_factor) or 1,
			"rate":                rate,
			"amount":              rate * qty,
			"purchase_receipt":    pr.name,
			"purchase_order":      pr_item.purchase_order or "",
			"batch_no":            pr_item.batch_no or "",
		})

	if not pi.items:
		frappe.throw(_("No items to invoice"))

	pi.flags.ignore_permissions = True
	pi.flags.ignore_mandatory   = True
	pi.insert()
	frappe.db.commit()
	return {"name": pi.name, "status": pi.status}


@frappe.whitelist()
def submit_purchase_invoice(name):
	"""Submit a draft Purchase Invoice."""
	pi = frappe.get_doc("Purchase Invoice", name)
	if pi.docstatus != 0:
		frappe.throw(_("Only draft Purchase Invoices can be submitted"))
	pi.flags.ignore_permissions = True
	pi.submit()
	frappe.db.commit()
	return {"name": pi.name, "status": pi.status}


@frappe.whitelist()
def create_standalone_purchase_receipt_draft(supplier, posting_date, warehouse, items):
	"""
	Create a draft Purchase Receipt without a source Purchase Order.
	items: JSON list of {item_code, item_name, qty, rate, uom}
	"""
	items = frappe.parse_json(items) if isinstance(items, str) else (items or [])
	if not items:
		frappe.throw(_("At least one item is required"))

	company    = _get_company()
	def_wh     = warehouse or _get_warehouse()
	buying_pl  = _get_buying_price_list()

	pr = frappe.new_doc("Purchase Receipt")
	pr.supplier          = supplier
	pr.company           = company
	pr.posting_date      = posting_date or today()
	pr.posting_time      = nowtime()
	pr.buying_price_list = buying_pl

	for it in items:
		item_code = it.get("item_code")
		if not item_code:
			continue
		qty = flt(it.get("qty") or 0)
		if qty <= 0:
			continue
		item_doc = frappe.get_cached_doc("Item", item_code)
		pr.append("items", {
			"item_code":         item_code,
			"item_name":         it.get("item_name") or item_doc.item_name,
			"qty":               qty,
			"received_qty":      qty,
			"uom":               it.get("uom") or item_doc.stock_uom,
			"stock_uom":         item_doc.stock_uom,
			"conversion_factor": 1,
			"rate":              flt(it.get("rate") or 0),
			"amount":            flt(it.get("rate") or 0) * qty,
			"warehouse":         def_wh,
		})

	if not pr.items:
		frappe.throw(_("No valid items provided"))

	pr.flags.ignore_permissions = True
	pr.flags.ignore_mandatory   = True
	pr.insert()
	frappe.db.commit()
	return {"name": pr.name, "status": pr.status}


@frappe.whitelist()
def create_standalone_purchase_invoice(supplier, posting_date, supplier_invoice_no, items):
	"""
	Create a draft Purchase Invoice without a source Purchase Receipt.
	items: JSON list of {item_code, item_name, qty, rate, uom}
	"""
	items = frappe.parse_json(items) if isinstance(items, str) else (items or [])
	if not items:
		frappe.throw(_("At least one item is required"))

	company   = _get_company()
	buying_pl = _get_buying_price_list()

	pi = frappe.new_doc("Purchase Invoice")
	pi.supplier             = supplier
	pi.company              = company
	pi.posting_date         = posting_date or today()
	pi.buying_price_list    = buying_pl
	if supplier_invoice_no:
		pi.bill_no   = supplier_invoice_no
		pi.bill_date = posting_date or today()

	for it in items:
		item_code = it.get("item_code")
		if not item_code:
			continue
		qty = flt(it.get("qty") or 0)
		if qty <= 0:
			continue
		item_doc = frappe.get_cached_doc("Item", item_code)
		rate = flt(it.get("rate") or 0)
		pi.append("items", {
			"item_code":         item_code,
			"item_name":         it.get("item_name") or item_doc.item_name,
			"qty":               qty,
			"uom":               it.get("uom") or item_doc.stock_uom,
			"stock_uom":         item_doc.stock_uom,
			"conversion_factor": 1,
			"rate":              rate,
			"amount":            rate * qty,
		})

	if not pi.items:
		frappe.throw(_("No valid items provided"))

	pi.flags.ignore_permissions = True
	pi.flags.ignore_mandatory   = True
	pi.insert()
	frappe.db.commit()
	return {"name": pi.name, "status": pi.status}
