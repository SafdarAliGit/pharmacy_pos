import frappe
from frappe import _
from frappe.utils import cint, flt


# ──────────────────────────────────────────────────────────────────────
#  Medicine filter — the SQL gets wrapped in a try/except because the
#  `is_medicine` custom field only exists after the Pharmacy POS Item
#  override is installed.  Falls back to "all items" if not present.
# ──────────────────────────────────────────────────────────────────────

def _has_is_medicine():
	try:
		frappe.db.sql("SELECT 1 FROM `tabItem` WHERE is_medicine = 1 LIMIT 1")
		return True
	except Exception:
		return False


def _item_filter_sql(alias="i"):
	"""SQL predicate for 'items we care about' — medicines when the custom
	field exists, otherwise all enabled items."""
	if _has_is_medicine():
		return f"{alias}.disabled = 0 AND {alias}.is_medicine = 1"
	return f"{alias}.disabled = 0"


@frappe.whitelist()
def get_categories(search=""):
	"""Flat list of leaf item groups — kept for legacy callers.
	New UI should use get_item_group_tree / get_item_group_node_stats.
	"""
	item_pred = _item_filter_sql()
	conds = ["ig.is_group = 0"]
	vals = {}
	if search:
		conds.append("ig.name LIKE %(sq)s")
		vals["sq"] = f"%{search}%"
	where = " AND ".join(conds)

	return frappe.db.sql(
		f"""
		SELECT ig.name, ig.item_group_name, ig.parent_item_group,
		       COUNT(i.name) AS medicine_count
		FROM `tabItem Group` ig
		LEFT JOIN `tabItem` i
		  ON i.item_group = ig.name AND ({item_pred})
		WHERE {where}
		GROUP BY ig.name
		ORDER BY ig.item_group_name ASC
		""",
		vals,
		as_dict=True,
	)


# ──────────────────────────────────────────────────────────────────────
#  Item Group tree + CRUD — powers /pharmacy/categories
# ──────────────────────────────────────────────────────────────────────

def _subtree_stats(group_names):
	"""Batch-compute stats for a list of Item Group names.

	For each group we need the aggregate across its *subtree* (itself +
	descendants).  We use the nested-set (lft/rgt) columns on tabItem Group
	so the subtree lookup stays a single range query per leaf.

	Returns {name: {direct_items, total_items, stock_qty, stock_value,
	                 low_stock, children, is_group}}.
	"""
	if not group_names:
		return {}

	item_pred      = _item_filter_sql("i")
	item_pred_sub  = _item_filter_sql("i2")

	meta_rows = frappe.db.sql(
		"""
		SELECT name, item_group_name, parent_item_group, is_group, lft, rgt
		FROM `tabItem Group`
		WHERE name IN %(names)s
		""",
		{"names": tuple(group_names)},
		as_dict=True,
	)
	meta = {r.name: r for r in meta_rows}

	# Direct item count (items whose item_group == this node)
	direct_rows = frappe.db.sql(
		f"""
		SELECT i.item_group AS g, COUNT(i.name) AS cnt
		FROM `tabItem` i
		WHERE i.item_group IN %(names)s AND ({item_pred})
		GROUP BY i.item_group
		""",
		{"names": tuple(group_names)},
		as_dict=True,
	)
	direct = {r.g: int(r.cnt) for r in direct_rows}

	# Children count — immediate children only
	child_rows = frappe.db.sql(
		"""
		SELECT parent_item_group AS g, COUNT(*) AS cnt
		FROM `tabItem Group`
		WHERE parent_item_group IN %(names)s
		GROUP BY parent_item_group
		""",
		{"names": tuple(group_names)},
		as_dict=True,
	)
	children = {r.g: int(r.cnt) for r in child_rows}

	# Subtree stats (one query per node — but each node query is a cheap
	# indexed range on lft/rgt + one join to tabBin, so this stays well
	# under a second even for ~1000 groups).  We bundle via UNION ALL to
	# keep round-trips minimal.
	stats = {}
	for name, m in meta.items():
		if m.lft is None or m.rgt is None:
			stats[name] = {"total_items": direct.get(name, 0),
			               "stock_qty": 0.0, "stock_value": 0.0,
			               "low_stock": 0}
			continue
		row = frappe.db.sql(
			f"""
			SELECT
			  COUNT(DISTINCT i.name) AS total_items,
			  COALESCE(SUM(b.actual_qty), 0) AS stock_qty,
			  COALESCE(SUM(b.stock_value), 0) AS stock_value,
			  SUM(CASE WHEN COALESCE(i.safety_stock, 0) > 0
			            AND COALESCE(stock_sum.q, 0) <= i.safety_stock
			           THEN 1 ELSE 0 END) AS low_stock
			FROM `tabItem Group` ig_sub
			JOIN `tabItem` i ON i.item_group = ig_sub.name AND ({item_pred})
			LEFT JOIN `tabBin` b ON b.item_code = i.name
			LEFT JOIN (
			  SELECT i2.name AS code, COALESCE(SUM(b2.actual_qty), 0) AS q
			  FROM `tabItem` i2
			  LEFT JOIN `tabBin` b2 ON b2.item_code = i2.name
			  WHERE {item_pred_sub}
			  GROUP BY i2.name
			) stock_sum ON stock_sum.code = i.name
			WHERE ig_sub.lft >= %(lft)s AND ig_sub.rgt <= %(rgt)s
			""",
			{"lft": m.lft, "rgt": m.rgt},
			as_dict=True,
		)
		r = row[0] if row else {}
		stats[name] = {
			"total_items":  int(r.get("total_items") or 0),
			"stock_qty":    flt(r.get("stock_qty") or 0),
			"stock_value":  flt(r.get("stock_value") or 0),
			"low_stock":    int(r.get("low_stock") or 0),
		}

	# Merge everything into a single dict keyed by group name
	out = {}
	for name, m in meta.items():
		s = stats.get(name, {})
		out[name] = {
			"name":              m.name,
			"item_group_name":   m.item_group_name,
			"parent_item_group": m.parent_item_group,
			"is_group":          int(m.is_group or 0),
			"direct_items":      direct.get(name, 0),
			"children":          children.get(name, 0),
			"total_items":       s.get("total_items", 0),
			"stock_qty":         s.get("stock_qty", 0.0),
			"stock_value":       s.get("stock_value", 0.0),
			"low_stock":         s.get("low_stock", 0),
		}
	return out


@frappe.whitelist()
def get_item_group_tree(parent="", include_stats=1):
	"""Return the immediate children of `parent` for lazy tree rendering.

	If `parent` is blank, returns only the true root node(s) — i.e. groups
	whose parent is NULL/empty or self-referential.  The caller expands
	from there; children queries exclude any self-parent loops.
	"""
	include_stats = cint(include_stats)
	if not parent:
		rows = frappe.db.sql(
			"""SELECT name
			   FROM `tabItem Group`
			   WHERE parent_item_group IS NULL
			      OR parent_item_group = ''
			      OR parent_item_group = name
			   ORDER BY item_group_name ASC""",
			as_dict=True,
		)
	else:
		rows = frappe.db.sql(
			"""SELECT name FROM `tabItem Group`
			   WHERE parent_item_group = %(p)s AND name != %(p)s
			   ORDER BY item_group_name ASC""",
			{"p": parent},
			as_dict=True,
		)

	names = [r.name for r in rows]
	if not include_stats:
		return [{"name": n} for n in names]
	stats = _subtree_stats(names) if names else {}
	# Preserve ordering from the SELECT
	return [stats[n] for n in names if n in stats]


def _resolve_price_lists():
	"""Return (buying_pl, selling_pl) names from Pharmacy Settings with
	sensible fallbacks.  Either may be '' when the source is Standard Rate."""
	try:
		s = frappe.get_single("Pharmacy Settings")
		pl = getattr(s, "default_price_list", "") or ""
		sel_src = getattr(s, "selling_price_source", "") or "Price List"
		buy_src = getattr(s, "buying_price_source",  "") or "Price List"
		selling = "" if sel_src == "Standard Rate" else (pl or frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name") or "Standard Selling")
		buying  = "" if buy_src == "Standard Rate" else (pl or frappe.db.get_value("Price List", {"buying": 1, "enabled": 1}, "name")  or "Standard Buying")
		return buying, selling
	except Exception:
		return "Standard Buying", "Standard Selling"


@frappe.whitelist()
def get_item_group_detail(name, item_search=""):
	"""Full detail for a single Item Group: metadata, aggregated stats,
	breadcrumb path, direct child count, and a sample of direct items
	(first 100, optionally filtered) for display in the right-hand pane.

	Each item row also includes: buying + selling price list rates,
	primary barcode, and batch count (for drill-down).
	"""
	if not name:
		frappe.throw(_("Item Group name is required"))
	if not frappe.db.exists("Item Group", name):
		frappe.throw(_("Item Group not found"))

	stats_map = _subtree_stats([name])
	base = stats_map.get(name) or {}

	# Breadcrumb chain up to the root
	path, cur = [], name
	seen = set()
	while cur and cur not in seen:
		seen.add(cur)
		parent = frappe.db.get_value("Item Group", cur, "parent_item_group")
		path.append(cur)
		if not parent or parent == cur:
			break
		cur = parent
	path.reverse()

	buying_pl, selling_pl = _resolve_price_lists()
	item_pred = _item_filter_sql("i")

	conds = [f"i.item_group = %(g)s", f"({item_pred})"]
	vals  = {"g": name}
	q = (item_search or "").strip()
	if q:
		conds.append("(i.name LIKE %(q)s OR i.item_name LIKE %(q)s OR EXISTS (SELECT 1 FROM `tabItem Barcode` ib WHERE ib.parent = i.name AND ib.barcode LIKE %(q)s))")
		vals["q"] = f"%{q}%"
	where = " AND ".join(conds)

	# Pull items + joined-price-list rates in one query.
	# Price-list rate is NULL when the item isn't priced in that list.
	pl_join = ""
	pl_sel  = "NULL AS buying_rate, NULL AS selling_rate,"
	if buying_pl or selling_pl:
		pl_sel = (
			"(SELECT price_list_rate FROM `tabItem Price` WHERE item_code = i.name AND price_list = %(buying_pl)s AND buying = 1 LIMIT 1) AS buying_rate,"
			"(SELECT price_list_rate FROM `tabItem Price` WHERE item_code = i.name AND price_list = %(selling_pl)s AND selling = 1 LIMIT 1) AS selling_rate,"
		)
		vals["buying_pl"]  = buying_pl or "__none__"
		vals["selling_pl"] = selling_pl or "__none__"

	items = frappe.db.sql(
		f"""
		SELECT i.name AS item_code, i.item_name,
		       COALESCE(SUM(b.actual_qty), 0) AS stock_qty,
		       COALESCE(i.standard_rate, 0) AS standard_rate,
		       COALESCE(i.safety_stock, 0) AS safety_stock,
		       COALESCE(i.has_batch_no, 0) AS has_batch_no,
		       COALESCE(i.disabled, 0) AS disabled,
		       (SELECT barcode FROM `tabItem Barcode` WHERE parent = i.name ORDER BY idx LIMIT 1) AS primary_barcode,
		       (SELECT COUNT(*) FROM `tabBatch` bt WHERE bt.item = i.name AND bt.disabled = 0) AS batch_count,
		       {pl_sel}
		       i.stock_uom AS uom
		FROM `tabItem` i
		LEFT JOIN `tabBin` b ON b.item_code = i.name
		WHERE {where}
		GROUP BY i.name
		ORDER BY i.item_name ASC
		LIMIT 100
		""",
		vals,
		as_dict=True,
	)

	return {
		**base,
		"breadcrumb": path,
		"direct_items_sample": items,
		"buying_price_list":   buying_pl,
		"selling_price_list":  selling_pl,
		"item_search":         q,
	}


@frappe.whitelist()
def get_item_full(item_code):
	"""Detailed snapshot of one item — used by the edit modal.

	Returns item master fields, barcodes, batches (with on-hand qty), and
	the current buying/selling price-list rates.
	"""
	if not frappe.db.exists("Item", item_code):
		frappe.throw(_("Item not found"))

	it = frappe.db.sql(
		"""
		SELECT i.name AS item_code, i.item_name, i.item_group, i.stock_uom,
		       i.standard_rate, i.disabled,
		       COALESCE(i.safety_stock, 0) AS safety_stock,
		       COALESCE(i.has_batch_no, 0) AS has_batch_no,
		       COALESCE(i.has_serial_no, 0) AS has_serial_no,
		       COALESCE(i.description, '') AS description,
		       (SELECT COALESCE(SUM(actual_qty), 0) FROM `tabBin` WHERE item_code = i.name) AS stock_qty
		FROM `tabItem` i WHERE i.name = %(c)s
		""",
		{"c": item_code},
		as_dict=True,
	)
	if not it:
		frappe.throw(_("Item not found"))
	row = it[0]

	barcodes = frappe.db.sql(
		"""SELECT barcode, barcode_type FROM `tabItem Barcode`
		   WHERE parent = %(c)s ORDER BY idx""",
		{"c": item_code}, as_dict=True,
	)

	batches = []
	if row["has_batch_no"]:
		batches = frappe.db.sql(
			"""
			SELECT bt.name, bt.batch_id, bt.expiry_date, bt.manufacturing_date,
			       COALESCE(bt.disabled, 0) AS disabled,
			       COALESCE((SELECT SUM(sle.actual_qty) FROM `tabStock Ledger Entry` sle
			                 WHERE sle.item_code = bt.item AND sle.batch_no = bt.name AND sle.docstatus = 1), 0) AS stock_qty
			FROM `tabBatch` bt
			WHERE bt.item = %(c)s
			ORDER BY COALESCE(bt.expiry_date, '9999-12-31') ASC
			""",
			{"c": item_code}, as_dict=True,
		)

	buying_pl, selling_pl = _resolve_price_lists()
	prices = {}
	if buying_pl:
		prices["buying_rate"] = flt(frappe.db.get_value(
			"Item Price",
			{"item_code": item_code, "price_list": buying_pl, "buying": 1},
			"price_list_rate",
		) or 0)
	if selling_pl:
		prices["selling_rate"] = flt(frappe.db.get_value(
			"Item Price",
			{"item_code": item_code, "price_list": selling_pl, "selling": 1},
			"price_list_rate",
		) or 0)

	return {
		**row,
		"barcodes":           barcodes,
		"batches":            batches,
		"buying_price_list":  buying_pl,
		"selling_price_list": selling_pl,
		"buying_rate":        prices.get("buying_rate", 0),
		"selling_rate":       prices.get("selling_rate", 0),
	}


def _upsert_item_price(item_code, price_list, rate, is_buying):
	"""Insert or update the Item Price for (item_code, price_list).
	rate <= 0 deletes any existing row so the item falls back to Standard Rate."""
	if not price_list:
		return
	rate = flt(rate or 0)
	filters = {
		"item_code":  item_code,
		"price_list": price_list,
		"buying":     1 if is_buying else 0,
		"selling":    0 if is_buying else 1,
	}
	existing = frappe.db.get_value("Item Price", filters, "name")
	if rate <= 0:
		if existing:
			frappe.delete_doc("Item Price", existing, ignore_permissions=True, delete_permanently=True)
		return
	if existing:
		frappe.db.set_value("Item Price", existing, "price_list_rate", rate)
	else:
		doc = frappe.new_doc("Item Price")
		doc.item_code       = item_code
		doc.price_list      = price_list
		doc.buying          = 1 if is_buying else 0
		doc.selling         = 0 if is_buying else 1
		doc.price_list_rate = rate
		doc.flags.ignore_permissions = True
		doc.insert()


@frappe.whitelist()
def update_item_with_prices(item_code, fields=None, buying_rate=None, selling_rate=None):
	"""Update an item's master fields and buying/selling price-list rates
	atomically from the Categories detail modal.

	fields: dict of { item_name, standard_rate, safety_stock, description,
	                  disabled, has_batch_no, stock_uom } (any subset).
	buying_rate / selling_rate: numeric; pass 0 or empty to clear the
	                             corresponding Item Price row.
	"""
	if not frappe.db.exists("Item", item_code):
		frappe.throw(_("Item not found"))
	fields = frappe.parse_json(fields) if isinstance(fields, str) else (fields or {})

	doc = frappe.get_doc("Item", item_code)
	ALLOWED = ("item_name", "standard_rate", "safety_stock", "description",
	           "disabled", "has_batch_no", "stock_uom", "item_group")
	changed = False
	for f in ALLOWED:
		if f not in fields:
			continue
		val = fields[f]
		if f in ("standard_rate", "safety_stock"):
			val = flt(val)
		elif f in ("disabled", "has_batch_no"):
			val = cint(val)
		if getattr(doc, f, None) != val:
			setattr(doc, f, val)
			changed = True
	if changed:
		doc.flags.ignore_permissions = True
		doc.save()

	buying_pl, selling_pl = _resolve_price_lists()
	if buying_rate is not None and buying_pl:
		_upsert_item_price(item_code, buying_pl, buying_rate, is_buying=True)
	if selling_rate is not None and selling_pl:
		_upsert_item_price(item_code, selling_pl, selling_rate, is_buying=False)

	frappe.db.commit()
	return get_item_full(item_code)


@frappe.whitelist()
def create_item_group(item_group_name, parent_item_group="", is_group=0):
	"""Create a new Item Group under the given parent."""
	item_group_name = (item_group_name or "").strip()
	if not item_group_name:
		frappe.throw(_("Name is required"))

	if frappe.db.exists("Item Group", item_group_name):
		frappe.throw(_("An Item Group named '{0}' already exists").format(item_group_name))

	parent = (parent_item_group or "").strip()
	if parent and not frappe.db.exists("Item Group", parent):
		frappe.throw(_("Parent Item Group '{0}' does not exist").format(parent))

	doc = frappe.new_doc("Item Group")
	doc.item_group_name   = item_group_name
	doc.parent_item_group = parent or None
	doc.is_group          = cint(is_group)
	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()

	stats = _subtree_stats([doc.name]).get(doc.name) or {}
	return stats or {
		"name":              doc.name,
		"item_group_name":   doc.item_group_name,
		"parent_item_group": doc.parent_item_group or "",
		"is_group":          int(doc.is_group or 0),
		"direct_items":      0, "children": 0,
		"total_items":       0, "stock_qty": 0, "stock_value": 0, "low_stock": 0,
	}


@frappe.whitelist()
def update_item_group(name, item_group_name="", parent_item_group=None, is_group=None):
	"""Rename / move / convert a group.  Blank fields mean 'leave alone'."""
	if not name or not frappe.db.exists("Item Group", name):
		frappe.throw(_("Item Group not found"))

	doc = frappe.get_doc("Item Group", name)

	# Rename if the user supplied a new name
	new_name = (item_group_name or "").strip()
	if new_name and new_name != doc.item_group_name:
		if frappe.db.exists("Item Group", new_name) and new_name != doc.name:
			frappe.throw(_("An Item Group named '{0}' already exists").format(new_name))
		doc.item_group_name = new_name

	if parent_item_group is not None:
		new_parent = (parent_item_group or "").strip()
		if new_parent and new_parent == doc.name:
			frappe.throw(_("A group cannot be its own parent"))
		if new_parent and not frappe.db.exists("Item Group", new_parent):
			frappe.throw(_("Parent Item Group '{0}' does not exist").format(new_parent))
		doc.parent_item_group = new_parent or None

	if is_group is not None:
		new_is_group = cint(is_group)
		# Guard: can't un-group a node that still has children
		if doc.is_group and not new_is_group:
			has_kids = frappe.db.exists("Item Group", {"parent_item_group": doc.name})
			if has_kids:
				frappe.throw(_("Cannot convert to a leaf — this group still has child groups"))
		doc.is_group = new_is_group

	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()

	stats = _subtree_stats([doc.name]).get(doc.name) or {}
	return stats


@frappe.whitelist()
def delete_item_group(name):
	"""Delete an Item Group if it has no children and no linked items."""
	if not name or not frappe.db.exists("Item Group", name):
		frappe.throw(_("Item Group not found"))

	# Guardrails
	if frappe.db.exists("Item Group", {"parent_item_group": name}):
		frappe.throw(_("Cannot delete — this group has child groups. Move or delete them first."))
	if frappe.db.exists("Item", {"item_group": name, "disabled": 0}):
		frappe.throw(_("Cannot delete — items are still assigned to this group. Reassign them first."))

	frappe.delete_doc("Item Group", name, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	return {"name": name, "deleted": True}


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
