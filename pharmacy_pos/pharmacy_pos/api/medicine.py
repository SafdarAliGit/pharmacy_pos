import frappe
from frappe import _
from frappe.utils import cint, flt


def _has_medicine_custom_fields():
    """Return True when pharmacy custom fields are present on tabItem."""
    try:
        frappe.db.sql("SELECT 1 FROM `tabItem` WHERE 0=1 AND `is_medicine`=1 AND `generic_name`=''")
        return True
    except Exception:
        return False


def _has_fulltext_index():
    """Return True when the ph_medicine_search FULLTEXT index exists."""
    return bool(
        frappe.db.sql(
            "SELECT 1 FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "  AND TABLE_NAME   = 'tabItem' "
            "  AND INDEX_NAME   = 'ph_medicine_search' "
            "LIMIT 1"
        )
    )


def _fulltext_query(raw):
    """Convert a plain search string to MariaDB FULLTEXT boolean mode syntax."""
    words = [w for w in raw.split() if len(w) >= 2]
    if not words:
        return raw
    return " ".join(f"+{w}*" for w in words)


def _apply_search(query, conditions, values, has_custom):
    """Append the most capable search condition available."""
    # Exact item barcode scan
    barcode = frappe.db.sql(
        "SELECT parent FROM `tabItem Barcode` WHERE barcode = %(q)s LIMIT 1",
        {"q": query},
    )
    if barcode:
        conditions.append("i.name = %(barcode_item)s")
        values["barcode_item"] = barcode[0][0]
        return

    # Exact batch_no / batch_id scan (scanning the batch label on a pack)
    batch_hit = frappe.db.sql(
        "SELECT item FROM `tabBatch` WHERE (name = %(q)s OR batch_id = %(q)s) AND disabled = 0 LIMIT 1",
        {"q": query},
    )
    if batch_hit:
        conditions.append("i.name = %(batch_hit_code)s")
        values["batch_hit_code"] = batch_hit[0][0]
        return

    like_q = f"%{query}%"
    barcode_cond = (
        "EXISTS (SELECT 1 FROM `tabItem Barcode` ib "
        "WHERE ib.parent = i.name AND ib.barcode LIKE %(like_q)s)"
    )
    batch_no_cond = (
        "EXISTS (SELECT 1 FROM `tabBatch` bt WHERE bt.item = i.name AND bt.disabled = 0 "
        "AND (bt.name LIKE %(like_q)s OR COALESCE(bt.batch_id,'') LIKE %(like_q)s))"
    )

    if has_custom and _has_fulltext_index():
        conditions.append(
            "(MATCH(i.item_name, i.generic_name, i.salt_composition, i.item_code) "
            "AGAINST (%(ft_q)s IN BOOLEAN MODE) "
            f"OR {barcode_cond} OR {batch_no_cond})"
        )
        values["ft_q"] = _fulltext_query(query)
        values["like_q"] = like_q
    elif has_custom:
        conditions.append(
            f"(i.item_name LIKE %(like_q)s OR i.item_code LIKE %(like_q)s "
            f"OR COALESCE(i.generic_name,'') LIKE %(like_q)s "
            f"OR COALESCE(i.salt_composition,'') LIKE %(like_q)s "
            f"OR {barcode_cond} OR {batch_no_cond})"
        )
        values["like_q"] = like_q
    else:
        if frappe.db.has_column("Item", "generic_name"):
            conditions.append(
                f"(i.item_name LIKE %(like_q)s OR i.item_code LIKE %(like_q)s "
                f"OR COALESCE(i.generic_name,'') LIKE %(like_q)s "
                f"OR COALESCE(i.salt_composition,'') LIKE %(like_q)s "
                f"OR {barcode_cond} OR {batch_no_cond})"
            )
        else:
            conditions.append(
                f"(i.item_name LIKE %(like_q)s OR i.item_code LIKE %(like_q)s "
                f"OR {barcode_cond} OR {batch_no_cond})"
            )
        values["like_q"] = like_q


def _resolve_selling_price_list(price_list_arg):
    """Resolve which selling price list to use.

    - If caller passes a non-empty string other than '__auto__': use it as-is
      (explicit override, e.g. from the price-lists management page).
    - If caller passes '' or '__auto__': read Pharmacy Settings and decide:
        * selling_price_source == 'Standard Rate' → return '' (no price list join)
        * selling_price_source == 'Price List'    → return configured default_price_list
                                                     or 'Standard Selling' as fallback
    """
    price_list_arg = (price_list_arg or "").strip()
    if price_list_arg and price_list_arg != "__auto__":
        return price_list_arg
    try:
        s = frappe.get_single("Pharmacy Settings")
        src = getattr(s, "selling_price_source", "") or "Price List"
        if src == "Standard Rate":
            return ""
        pl = getattr(s, "default_price_list", "") or ""
        return pl or frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name") or "Standard Selling"
    except Exception:
        return "Standard Selling"


@frappe.whitelist()
def search_medicine(
    query="",
    page=1,
    page_size=20,
    dosage_form="",
    is_otc=None,
    requires_prescription=None,
    warehouse="",
    price_list="",
):
    """Return paginated, filtered medicine list with aggregated stock.

    price_list controls which selling price is returned:
      - Explicit name  → use that list (price-lists page, overrides)
      - '' or '__auto__' → auto-detect from Pharmacy Settings:
            selling_price_source='Standard Rate' → standard_rate only
            selling_price_source='Price List'    → configured default_price_list
    """
    page = max(1, cint(page))
    page_size = min(max(1, cint(page_size) or 20), 100)
    offset = (page - 1) * page_size
    query = (query or "").strip()
    price_list = _resolve_selling_price_list(price_list)

    has_custom = _has_medicine_custom_fields()

    conditions = ["i.disabled = 0"]
    values = {}

    if has_custom:
        conditions.append("i.is_medicine = 1")

        if dosage_form:
            conditions.append("i.dosage_form = %(dosage_form)s")
            values["dosage_form"] = dosage_form

        if is_otc not in (None, ""):
            conditions.append("i.is_otc = %(is_otc)s")
            values["is_otc"] = cint(is_otc)

        if requires_prescription not in (None, ""):
            conditions.append("i.requires_prescription = %(requires_prescription)s")
            values["requires_prescription"] = cint(requires_prescription)

    if query:
        _apply_search(query, conditions, values, has_custom)

    where_clause = " AND ".join(conditions)

    total = frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabItem` i WHERE {where_clause}", values
    )[0][0]

    # Aggregate stock across all warehouses unless a specific warehouse is requested
    if warehouse:
        stock_join = (
            "LEFT JOIN `tabBin` b "
            "ON b.item_code = i.name AND b.warehouse = %(warehouse)s"
        )
        stock_col = "COALESCE(b.actual_qty, 0) AS actual_qty"
        values["warehouse"] = warehouse
    else:
        stock_join = (
            "LEFT JOIN ("
            "  SELECT item_code, SUM(actual_qty) AS actual_qty "
            "  FROM `tabBin` GROUP BY item_code"
            ") b ON b.item_code = i.name"
        )
        stock_col = "COALESCE(b.actual_qty, 0) AS actual_qty"

    if has_custom:
        select_custom = (
            "i.generic_name, i.salt_composition, i.strength, i.dosage_form, "
            "i.is_otc, i.requires_prescription, i.controlled_substance, i.manufacturer, "
            "COALESCE(i.has_batch_no, 0) AS has_batch_no,"
        )
    else:
        select_custom = "NULL AS generic_name, NULL AS salt_composition, NULL AS strength, NULL AS dosage_form, 0 AS is_otc, 0 AS requires_prescription, 0 AS controlled_substance, NULL AS manufacturer, COALESCE(i.has_batch_no, 0) AS has_batch_no,"

    if price_list:
        pl_join = (
            "LEFT JOIN `tabItem Price` ip "
            "ON ip.item_code = i.name "
            "   AND ip.price_list = %(price_list)s "
            "   AND ip.selling = 1"
        )
        pl_col = "ip.price_list_rate,"
        values["price_list"] = price_list
    else:
        pl_join = ""
        pl_col  = "NULL AS price_list_rate,"

    sql = f"""
        SELECT
            i.name           AS item_code,
            i.item_name,
            i.image,
            i.stock_uom,
            {select_custom}
            i.standard_rate,
            {pl_col}
            {stock_col},
            (SELECT MIN(b.expiry_date) FROM `tabBatch` b
             WHERE b.item = i.name AND b.expiry_date IS NOT NULL AND b.batch_qty > 0
            ) AS nearest_expiry_date,
            uom_agg.uom_conversions
        FROM `tabItem` i
        {stock_join}
        {pl_join}
        LEFT JOIN (
            SELECT parent,
                   GROUP_CONCAT(CONCAT(uom, ':', conversion_factor) ORDER BY conversion_factor ASC SEPARATOR '|') AS uom_conversions
            FROM `tabUOM Conversion Detail`
            GROUP BY parent
        ) uom_agg ON uom_agg.parent = i.name
        WHERE {where_clause}
        ORDER BY i.item_name ASC
        LIMIT %(page_size)s OFFSET %(offset)s
    """
    values["page_size"] = page_size
    values["offset"] = offset

    items = frappe.db.sql(sql, values, as_dict=True)

    for it in items:
        raw = it.get("uom_conversions") or ""
        it["uom_conversions"] = [
            {"uom": p.split(":")[0], "conversion_factor": float(p.split(":")[1])}
            for p in raw.split("|") if ":" in p
        ] if raw else []
        it["nearest_expiry_date"] = str(it["nearest_expiry_date"]) if it.get("nearest_expiry_date") else ""

    # Attach available batches for batch-tracked items (FEFO order)
    _batch_codes = [it["item_code"] for it in items if it.get("has_batch_no")]
    if _batch_codes:
        _wh_cond   = "AND sle.warehouse = %(warehouse)s" if warehouse else ""
        _sle_vals  = {"codes": _batch_codes}
        if warehouse:
            _sle_vals["warehouse"] = warehouse
        # Primary: SLE-based accurate quantities (warehouse-scoped when warehouse given)
        _sle_rows = frappe.db.sql(f"""
            SELECT sle.item_code, sle.batch_no, bt.batch_id, bt.expiry_date,
                   bt.batch_qty,
                   SUM(sle.actual_qty) AS qty
            FROM `tabStock Ledger Entry` sle
            JOIN `tabBatch` bt ON bt.name = sle.batch_no
            WHERE sle.item_code IN %(codes)s
              AND sle.is_cancelled = 0
              AND bt.disabled = 0
              {_wh_cond}
            GROUP BY sle.item_code, sle.batch_no, bt.batch_id, bt.expiry_date, bt.batch_qty
            HAVING SUM(sle.actual_qty) > 0
            ORDER BY bt.expiry_date IS NULL ASC, bt.expiry_date ASC
        """, _sle_vals, as_dict=True)
        _batches_map = {}
        for _b in _sle_rows:
            _b["expiry_date"] = str(_b["expiry_date"]) if _b.get("expiry_date") else ""
            _b["batch_qty"] = flt(_b.get("batch_qty", 0))
            _b["qty"] = flt(_b.pop("qty", 0))
            _batches_map.setdefault(_b.pop("item_code"), []).append(_b)
        # Fallback: tabBatch.batch_qty for any batch not yet covered by SLE results.
        # This handles both items with no SLE at all AND items where a specific
        # batch has no SLE entries (e.g. received via non-standard flow).
        _sle_batch_nos = {b["batch_no"] for batches in _batches_map.values() for b in batches}
        for _b in frappe.db.sql("""
            SELECT bt.item AS item_code, bt.name AS batch_no, bt.batch_id, bt.expiry_date,
                   bt.batch_qty, bt.batch_qty AS qty
            FROM `tabBatch` bt
            WHERE bt.item IN %(codes)s AND bt.disabled = 0 AND bt.batch_qty > 0
            ORDER BY bt.expiry_date IS NULL ASC, bt.expiry_date ASC
        """, {"codes": _batch_codes}, as_dict=True):
            if _b["batch_no"] not in _sle_batch_nos:
                _b["expiry_date"] = str(_b["expiry_date"]) if _b.get("expiry_date") else ""
                _b["batch_qty"] = flt(_b.get("batch_qty", 0))
                _b["qty"] = flt(_b.pop("qty", 0))
                _batches_map.setdefault(_b.pop("item_code"), []).append(_b)
        for it in items:
            if it.get("has_batch_no"):
                batches = _batches_map.get(it["item_code"], [])
                # Re-sort to FEFO after merging SLE + tabBatch rows
                batches.sort(key=lambda b: (b["expiry_date"] == "", b["expiry_date"] or ""))
                it["batches"] = batches

    return {
        "items": items,
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "pages": max(1, -(-int(total) // page_size)),
    }


@frappe.whitelist()
def get_medicine_detail(item_code):
    """Return full medicine record plus stock, barcodes, and near-expiry batches."""
    if not item_code:
        frappe.throw(_("Item code is required"))

    has_custom = _has_medicine_custom_fields()

    if has_custom:
        fields = [
            "name", "item_name", "image", "description",
            "generic_name", "salt_composition", "strength", "dosage_form",
            "is_otc", "requires_prescription", "controlled_substance",
            "manufacturer", "drug_registration_no", "atc_code",
            "storage_condition", "pack_size",
            "standard_rate", "stock_uom", "is_medicine", "has_batch_no",
        ]
    else:
        fields = ["name", "item_name", "image", "description", "standard_rate", "stock_uom", "has_batch_no"]

    item = frappe.db.get_value("Item", item_code, fields, as_dict=True)

    if not item:
        frappe.throw(_("Item not found: {0}").format(item_code))

    item["item_code"] = item["name"]

    if has_custom and not item.get("is_medicine"):
        frappe.throw(_("Item {0} is not marked as a medicine").format(item_code))

    item["stock"] = frappe.db.sql(
        """
        SELECT
            b.warehouse,
            b.actual_qty,
            b.reserved_qty,
            (b.actual_qty - b.reserved_qty) AS available_qty
        FROM `tabBin` b
        WHERE b.item_code = %(item_code)s
        ORDER BY b.actual_qty DESC
        LIMIT 20
        """,
        {"item_code": item_code},
        as_dict=True,
    )

    item["uom_conversions"] = frappe.db.sql(
        "SELECT uom, conversion_factor FROM `tabUOM Conversion Detail` WHERE parent = %(ic)s ORDER BY conversion_factor ASC",
        {"ic": item_code},
        as_dict=True,
    )

    item["barcodes"] = frappe.db.sql(
        "SELECT barcode, barcode_type, uom FROM `tabItem Barcode` WHERE parent = %(ic)s ORDER BY idx",
        {"ic": item_code},
        as_dict=True,
    )

    item["batches"] = frappe.db.sql(
        """
        SELECT name, expiry_date, manufacturing_date, batch_qty
        FROM `tabBatch`
        WHERE item = %(ic)s AND disabled = 0
        ORDER BY expiry_date IS NULL ASC, expiry_date ASC, modified DESC
        LIMIT 50
        """,
        {"ic": item_code},
        as_dict=True,
    )
    for b in item["batches"]:
        b["expiry_date"] = str(b["expiry_date"]) if b.get("expiry_date") else ""
        b["manufacturing_date"] = str(b["manufacturing_date"]) if b.get("manufacturing_date") else ""

    return item


@frappe.whitelist()
def get_medicine_suggestions(query="", limit=8):
    """Return lightweight search suggestions for the global search bar."""
    query = (query or "").strip()
    if len(query) < 2:
        return []

    limit = min(cint(limit) or 8, 20)
    has_custom = _has_medicine_custom_fields()

    like_q = f"%{query}%"
    prefix_q = f"{query}%"

    bc_sub = "EXISTS (SELECT 1 FROM `tabItem Barcode` ib WHERE ib.parent = i.name AND ib.barcode LIKE %(q)s)"

    if has_custom:
        where = (
            f"i.is_medicine = 1 AND i.disabled = 0 AND ("
            f"  i.item_name LIKE %(q)s OR i.item_code LIKE %(q)s "
            f"  OR COALESCE(i.generic_name,'') LIKE %(q)s "
            f"  OR COALESCE(i.salt_composition,'') LIKE %(q)s "
            f"  OR {bc_sub}"
            f")"
        )
        select_extra = "i.generic_name, i.dosage_form,"
    elif frappe.db.has_column("Item", "generic_name"):
        where = (
            f"i.disabled = 0 AND ("
            f"  i.item_name LIKE %(q)s OR i.item_code LIKE %(q)s "
            f"  OR COALESCE(i.generic_name,'') LIKE %(q)s "
            f"  OR COALESCE(i.salt_composition,'') LIKE %(q)s "
            f"  OR {bc_sub}"
            f")"
        )
        select_extra = "i.generic_name, i.dosage_form,"
    else:
        where = (
            f"i.disabled = 0 AND ("
            f"  i.item_name LIKE %(q)s OR i.item_code LIKE %(q)s "
            f"  OR {bc_sub}"
            f")"
        )
        select_extra = "NULL AS generic_name, NULL AS dosage_form,"

    return frappe.db.sql(
        f"""
        SELECT
            i.name AS item_code,
            i.item_name,
            i.image,
            {select_extra}
            i.standard_rate,
            COALESCE(b.actual_qty, 0) AS actual_qty
        FROM `tabItem` i
        LEFT JOIN (
            SELECT item_code, SUM(actual_qty) AS actual_qty
            FROM `tabBin`
            GROUP BY item_code
        ) b ON b.item_code = i.name
        WHERE {where}
        ORDER BY
            CASE WHEN i.item_name LIKE %(prefix)s THEN 0 ELSE 1 END,
            i.item_name ASC
        LIMIT %(limit)s
        """,
        {"q": like_q, "prefix": prefix_q, "limit": limit},
        as_dict=True,
    )


def create_medicine_search_index():
    """Create FULLTEXT index on tabItem for fast medicine search (idempotent)."""
    if not _has_medicine_custom_fields():
        return

    if _has_fulltext_index():
        return

    try:
        frappe.db.sql(
            "ALTER TABLE `tabItem` "
            "ADD FULLTEXT INDEX `ph_medicine_search` "
            "(`item_name`, `item_code`, `generic_name`, `salt_composition`)"
        )
        frappe.db.commit()
    except Exception:
        pass  # Silently skip — LIKE fallback works fine without it


@frappe.whitelist()
def save_medicine(data):
    """Create or update a medicine (Item). Returns {item_code, is_new}."""
    import re
    from frappe.utils import flt as _flt
    data = frappe.parse_json(data) if isinstance(data, str) else data

    item_code = (data.get("item_code") or "").strip()
    is_new = not item_code or not frappe.db.exists("Item", item_code)

    if is_new:
        doc = frappe.new_doc("Item")
        if item_code:
            doc.item_code = item_code
        else:
            # Use item_name directly as item_code so both fields match and search finds the item by either
            base = (data.get("item_name") or "Medicine").strip()
            code, n = base, 1
            while frappe.db.exists("Item", code):
                code = f"{base} ({n})"; n += 1
            doc.item_code = code
        doc.is_medicine = 1
        doc.is_stock_item = 1
        doc.stock_uom = "Nos"
        doc.item_group = "Products"
    else:
        doc = frappe.get_doc("Item", item_code)

    item_name = (data.get("item_name") or "").strip()
    if not item_name:
        frappe.throw(_("Medicine name is required"))
    doc.item_name = item_name

    for field in ["generic_name", "salt_composition", "strength", "dosage_form",
                  "manufacturer", "drug_registration_no", "atc_code",
                  "storage_condition", "pack_size"]:
        val = data.get(field)
        if val is not None:
            setattr(doc, field, val)

    for field in ["is_otc", "requires_prescription", "controlled_substance"]:
        val = data.get(field)
        if val is not None:
            setattr(doc, field, cint(val))

    # has_batch_no handled after save to bypass ERPNext's submitted-transaction check
    _has_batch_no_requested = data.get("has_batch_no")
    if _has_batch_no_requested is not None and is_new:
        doc.has_batch_no = cint(_has_batch_no_requested)

    if data.get("image"):
        doc.image = data["image"]

    rate = _flt(data.get("standard_rate") or 0)
    if rate > 0:
        doc.standard_rate = rate

    expiry_date = (data.get("expiry_date") or "").strip()
    manufacturing_date = (data.get("manufacturing_date") or "").strip()

    doc.barcodes = []  # prevent ERPNext's EAN validator from running on save
    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    if is_new:
        doc.insert()
    else:
        doc.save()

    # Force has_batch_no for existing items via direct DB — ERPNext blocks changing
    # this through doc.save() when submitted transactions exist.
    if _has_batch_no_requested is not None and not is_new:
        frappe.db.set_value("Item", doc.name, "has_batch_no", cint(_has_batch_no_requested))
        frappe.db.commit()

    # Sync item price
    if rate > 0:
        try:
            price_list = "Standard Selling"
            existing = frappe.db.get_value(
                "Item Price",
                {"item_code": doc.name, "price_list": price_list, "selling": 1},
                "name",
            )
            if existing:
                frappe.db.set_value("Item Price", existing, "price_list_rate", rate)
            else:
                ip = frappe.new_doc("Item Price")
                ip.item_code = doc.name
                ip.price_list = price_list
                ip.selling = 1
                ip.price_list_rate = rate
                ip.flags.ignore_permissions = True
                ip.insert()
        except Exception:
            pass

    # Sync barcodes — insert via raw SQL to skip ERPNext's EAN format validation
    bc_list = data.get("barcodes")
    if isinstance(bc_list, list):
        frappe.db.delete("Item Barcode", {"parent": doc.name})
        for idx, bc in enumerate(bc_list):
            barcode_val = (bc.get("barcode") or "").strip()
            if not barcode_val:
                continue
            frappe.db.sql(
                """INSERT INTO `tabItem Barcode`
                   (`name`, `creation`, `modified`, `modified_by`, `owner`, `docstatus`,
                    `parent`, `parenttype`, `parentfield`, `idx`, `barcode`, `barcode_type`, `uom`)
                   VALUES (%(name)s, NOW(), NOW(), %(user)s, %(user)s, 0,
                           %(parent)s, 'Item', 'barcodes', %(idx)s, %(barcode)s, %(bt)s, %(uom)s)""",
                {
                    "name":    frappe.generate_hash("", 10),
                    "user":    frappe.session.user,
                    "parent":  doc.name,
                    "idx":     idx + 1,
                    "barcode": barcode_val,
                    "bt":      bc.get("barcode_type") or "",
                    "uom":     bc.get("uom") or "",
                },
            )

    frappe.db.commit()

    if expiry_date:
        batch = frappe.new_doc("Batch")
        batch.item = doc.name
        batch.expiry_date = expiry_date
        if manufacturing_date:
            batch.manufacturing_date = manufacturing_date
        batch.flags.ignore_permissions = True
        batch.insert()
        frappe.db.commit()

    return {"item_code": doc.name, "is_new": is_new}


@frappe.whitelist()
def disable_medicine(item_code):
    """Soft-delete a medicine by setting disabled=1."""
    if not frappe.db.exists("Item", item_code):
        frappe.throw(_("Item not found: {0}").format(item_code))
    frappe.db.set_value("Item", item_code, "disabled", 1)
    frappe.db.commit()
    return {"item_code": item_code}
