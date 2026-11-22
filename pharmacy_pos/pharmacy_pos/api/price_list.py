import frappe
from frappe import _
from frappe.utils import cint, flt


def _require_manager():
    roles = frappe.get_roles()
    if not any(r in roles for r in ("Pharmacy Manager", "Pharmacy Owner", "System Manager")):
        frappe.throw(_("Permission denied"), frappe.PermissionError)


@frappe.whitelist()
def get_price_lists():
    """Return all price lists (selling and buying) with item counts."""
    rows = frappe.db.sql(
        """
        SELECT
            pl.name,
            pl.price_list_name,
            pl.currency,
            pl.enabled,
            pl.selling,
            pl.buying,
            COUNT(ip.name) AS item_count
        FROM `tabPrice List` pl
        LEFT JOIN `tabItem Price` ip ON ip.price_list = pl.name
        WHERE pl.selling = 1 OR pl.buying = 1
        GROUP BY pl.name
        ORDER BY
            FIELD(pl.name, 'Standard Selling', 'Standard Buying') DESC,
            pl.selling DESC,
            pl.name ASC
        """,
        as_dict=True,
    )

    default_pl = (
        frappe.db.get_single_value("Pharmacy Settings", "default_price_list")
        or "Standard Selling"
    )

    return {"price_lists": rows, "default_price_list": default_pl}


def _is_buying_list(price_list):
    """Return True if this price list is a buying (not selling) list."""
    row = frappe.db.get_value(
        "Price List", price_list, ["selling", "buying"], as_dict=True
    )
    if not row:
        return False
    return bool(row.buying) and not bool(row.selling)


@frappe.whitelist()
def get_price_list_items(price_list, search="", page=1, page_size=20):
    """Return medicines with their prices (or absence) in a given price list."""
    page = max(1, cint(page))
    page_size = min(max(1, cint(page_size) or 20), 100)
    offset = (page - 1) * page_size
    search = (search or "").strip()

    # For buying lists Item Price rows have selling=0 / buying=1
    is_buying = _is_buying_list(price_list)
    ip_flag = "ip.buying = 1" if is_buying else "ip.selling = 1"

    conds = ["i.disabled = 0", "i.is_medicine = 1"]
    vals = {"price_list": price_list, "page_size": page_size, "offset": offset}

    if search:
        conds.append(
            "(i.item_name LIKE %(sq)s OR i.item_code LIKE %(sq)s "
            "OR COALESCE(i.generic_name,'') LIKE %(sq)s)"
        )
        vals["sq"] = f"%{search}%"

    where = " AND ".join(conds)

    total = frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabItem` i WHERE {where}", vals
    )[0][0]

    rows = frappe.db.sql(
        f"""
        SELECT
            i.name           AS item_code,
            i.item_name,
            COALESCE(i.generic_name, '')  AS generic_name,
            COALESCE(i.dosage_form, '')   AS dosage_form,
            COALESCE(i.strength, '')      AS strength,
            i.standard_rate,
            ip.price_list_rate,
            ip.name          AS item_price_name
        FROM `tabItem` i
        LEFT JOIN `tabItem Price` ip
            ON ip.item_code = i.name
            AND ip.price_list = %(price_list)s
            AND {ip_flag}
        WHERE {where}
        ORDER BY i.item_name ASC
        LIMIT %(page_size)s OFFSET %(offset)s
        """,
        vals,
        as_dict=True,
    )

    return {
        "items": rows,
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "pages": max(1, -(-int(total) // page_size)),
    }


@frappe.whitelist()
def set_item_price(price_list, item_code, price):
    """Create or update a single Item Price entry (works for selling and buying lists)."""
    _require_manager()
    price = flt(price)
    if price < 0:
        frappe.throw(_("Price cannot be negative"))

    if not frappe.db.exists("Item", item_code):
        frappe.throw(_("Item not found: {0}").format(item_code))

    is_buying = _is_buying_list(price_list)
    flag_filter = {"buying": 1} if is_buying else {"selling": 1}

    existing = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": price_list, **flag_filter},
        "name",
    )

    if existing:
        if price == 0:
            frappe.delete_doc("Item Price", existing, ignore_permissions=True)
        else:
            frappe.db.set_value("Item Price", existing, "price_list_rate", price)
    elif price > 0:
        ip = frappe.new_doc("Item Price")
        ip.item_code = item_code
        ip.price_list = price_list
        if is_buying:
            ip.buying = 1
            ip.selling = 0
        else:
            ip.selling = 1
        ip.price_list_rate = price
        ip.flags.ignore_permissions = True
        ip.insert()

    frappe.db.commit()
    return {"item_code": item_code, "price_list": price_list, "price": price}


@frappe.whitelist()
def bulk_update_prices(price_list, items):
    """Bulk set prices. items = [{"item_code": "X", "price": 100}, ...]"""
    _require_manager()
    items = frappe.parse_json(items) if isinstance(items, str) else items

    updated = 0
    for it in (items or []):
        item_code = (it.get("item_code") or "").strip()
        price = flt(it.get("price", 0))
        if not item_code:
            continue

        existing = frappe.db.get_value(
            "Item Price",
            {"item_code": item_code, "price_list": price_list, "selling": 1},
            "name",
        )
        if existing:
            frappe.db.set_value("Item Price", existing, "price_list_rate", price)
        elif price > 0:
            ip = frappe.new_doc("Item Price")
            ip.item_code = item_code
            ip.price_list = price_list
            ip.selling = 1
            ip.price_list_rate = price
            ip.flags.ignore_permissions = True
            ip.insert()
        updated += 1

    frappe.db.commit()
    return {"updated": updated}


@frappe.whitelist()
def get_medicine_item_groups():
    """Return item groups that have at least one active medicine."""
    rows = frappe.db.sql(
        """
        SELECT DISTINCT i.item_group
        FROM `tabItem` i
        WHERE i.is_medicine = 1 AND i.disabled = 0
          AND i.item_group IS NOT NULL AND i.item_group != ''
        ORDER BY i.item_group ASC
        """,
        as_dict=True,
    )
    return [r.item_group for r in rows]


@frappe.whitelist()
def apply_markup(price_list, markup_percent, base_price_list="",
                 item_group="", only_existing=0):
    """Apply a % markup over base prices to set/update prices in price_list.

    base_price_list: source of base prices; empty = item.standard_rate;
                     same as price_list = adjust current prices in-place.
    item_group:      restrict to this item group (category); empty = all.
    only_existing:   if truthy, skip items that have no price yet in price_list.
    """
    _require_manager()
    markup = flt(markup_percent)
    multiplier = 1 + (markup / 100)
    only_existing = cint(only_existing)
    item_group = (item_group or "").strip()

    # Build item_group filter clause
    ig_cond = "AND i.item_group = %(item_group)s" if item_group else ""

    if base_price_list:
        # Read all base prices first (safe even when base == price_list,
        # because rows are fully loaded into Python memory before any writes)
        rows = frappe.db.sql(
            f"""
            SELECT i.name AS item_code, ip.price_list_rate AS base_price
            FROM `tabItem` i
            JOIN `tabItem Price` ip
                ON ip.item_code = i.name
                AND ip.price_list = %(base_pl)s
                AND ip.selling = 1
            WHERE i.is_medicine = 1 AND i.disabled = 0 {ig_cond}
            """,
            {"base_pl": base_price_list, "item_group": item_group},
            as_dict=True,
        )
    else:
        rows = frappe.db.sql(
            f"SELECT name AS item_code, standard_rate AS base_price "
            f"FROM `tabItem` "
            f"WHERE is_medicine = 1 AND disabled = 0 AND standard_rate > 0 {ig_cond.replace('i.item_group', 'item_group')}",
            {"item_group": item_group},
            as_dict=True,
        )

    is_buying = _is_buying_list(price_list)
    flag_filter = {"buying": 1} if is_buying else {"selling": 1}

    updated = skipped = 0
    for row in rows:
        new_price = round(flt(row.base_price) * multiplier, 2)
        if new_price <= 0:
            skipped += 1
            continue

        existing = frappe.db.get_value(
            "Item Price",
            {"item_code": row.item_code, "price_list": price_list, **flag_filter},
            "name",
        )

        if only_existing and not existing:
            skipped += 1
            continue

        if existing:
            frappe.db.set_value("Item Price", existing, "price_list_rate", new_price)
        else:
            ip = frappe.new_doc("Item Price")
            ip.item_code = row.item_code
            ip.price_list = price_list
            if is_buying:
                ip.buying = 1
                ip.selling = 0
            else:
                ip.selling = 1
            ip.price_list_rate = new_price
            ip.flags.ignore_permissions = True
            ip.insert()
        updated += 1

    frappe.db.commit()
    return {"updated": updated, "skipped": skipped, "markup_percent": markup}


@frappe.whitelist()
def create_price_list(price_list_name, currency="PKR", list_type="selling"):
    """Create a new Price List (selling or buying)."""
    _require_manager()
    name = (price_list_name or "").strip()
    if not name:
        frappe.throw(_("Price list name is required"))
    if frappe.db.exists("Price List", name):
        frappe.throw(_("Price list '{0}' already exists").format(name))

    pl = frappe.new_doc("Price List")
    pl.price_list_name = name
    pl.currency = currency or "PKR"
    pl.enabled = 1
    if list_type == "buying":
        pl.buying = 1
        pl.selling = 0
    else:
        pl.selling = 1
    pl.flags.ignore_permissions = True
    pl.insert()
    frappe.db.commit()
    return {"name": pl.name}


@frappe.whitelist()
def delete_price_list(price_list):
    """Delete a price list and all its item prices."""
    _require_manager()
    default_pl = (
        frappe.db.get_single_value("Pharmacy Settings", "default_price_list")
        or "Standard Selling"
    )
    if price_list == default_pl:
        frappe.throw(_("Cannot delete the default price list"))
    if price_list in ("Standard Selling", "Standard Buying"):
        frappe.throw(_("Cannot delete the Standard price lists"))

    frappe.db.delete("Item Price", {"price_list": price_list})
    frappe.delete_doc("Price List", price_list, ignore_permissions=True, force=True)
    frappe.db.commit()
    return {"deleted": price_list}


@frappe.whitelist()
def copy_price_list(source_price_list, new_name, currency="PKR"):
    """Create a new price list by copying all prices from an existing one."""
    _require_manager()
    new_name = (new_name or "").strip()
    if not new_name:
        frappe.throw(_("New price list name is required"))
    if frappe.db.exists("Price List", new_name):
        frappe.throw(_("Price list '{0}' already exists").format(new_name))

    src_is_buying = _is_buying_list(source_price_list)

    pl = frappe.new_doc("Price List")
    pl.price_list_name = new_name
    pl.currency = currency or "PKR"
    pl.enabled = 1
    if src_is_buying:
        pl.buying = 1
        pl.selling = 0
    else:
        pl.selling = 1
    pl.flags.ignore_permissions = True
    pl.insert()

    ip_flag = "buying = 1" if src_is_buying else "selling = 1"
    source_prices = frappe.db.sql(
        f"SELECT item_code, price_list_rate FROM `tabItem Price` "
        f"WHERE price_list = %(src)s AND {ip_flag}",
        {"src": source_price_list},
        as_dict=True,
    )
    for sp in source_prices:
        ip = frappe.new_doc("Item Price")
        ip.item_code = sp.item_code
        ip.price_list = new_name
        if src_is_buying:
            ip.buying = 1
            ip.selling = 0
        else:
            ip.selling = 1
        ip.price_list_rate = sp.price_list_rate
        ip.flags.ignore_permissions = True
        ip.insert()

    frappe.db.commit()
    return {"name": new_name, "copied": len(source_prices)}


@frappe.whitelist()
def set_default_price_list(price_list):
    """Set the given price list as the pharmacy default."""
    _require_manager()
    if not frappe.db.exists("Price List", price_list):
        frappe.throw(_("Price list not found: {0}").format(price_list))
    s = frappe.get_single("Pharmacy Settings")
    s.default_price_list = price_list
    s.flags.ignore_permissions = True
    s.save()
    frappe.db.commit()
    return {"default_price_list": price_list}


@frappe.whitelist()
def set_item_standard_rate(item_code, standard_rate):
    """Update the standard_rate on an Item directly (from the price-list page)."""
    _require_manager()
    rate = flt(standard_rate)
    if rate < 0:
        frappe.throw(_("Price cannot be negative"))
    if not frappe.db.exists("Item", item_code):
        frappe.throw(_("Item not found: {0}").format(item_code))
    frappe.db.set_value("Item", item_code, "standard_rate", rate)
    frappe.db.commit()
    return {"item_code": item_code, "standard_rate": rate}


@frappe.whitelist()
def import_price_list_csv(price_list, csv_content, update_standard_rate=0):
    """Import/update prices from a CSV file.

    Expected columns (order-independent, case-sensitive):
      item_code        — required; identifies the Item
      price_list_rate  — optional; sets the price in `price_list`
      standard_rate    — optional; updates Item.standard_rate when
                         update_standard_rate = 1

    Rows with blank item_code are skipped.
    Rows where every editable price column is blank are skipped.
    Unknown items and bad numeric values are collected as errors.
    """
    _require_manager()
    update_std = cint(update_standard_rate)

    import csv as _csv, io as _io
    reader = _csv.DictReader(_io.StringIO(csv_content or ""))
    fieldnames = [f.strip() for f in (reader.fieldnames or [])]

    if "item_code" not in fieldnames:
        frappe.throw(_("CSV is missing the required 'item_code' column"))

    has_pl_col  = "price_list_rate" in fieldnames
    has_std_col = "standard_rate"   in fieldnames

    if not has_pl_col and not has_std_col:
        frappe.throw(_("CSV must contain at least one of: 'price_list_rate', 'standard_rate'"))

    is_buying   = _is_buying_list(price_list)
    flag_filter = {"buying": 1} if is_buying else {"selling": 1}

    updated = skipped = 0
    error_rows = []

    for row_num, raw in enumerate(reader, start=2):
        row = {k.strip(): (v or "").strip() for k, v in raw.items()}

        item_code = row.get("item_code", "").strip()
        if not item_code:
            skipped += 1
            continue

        pl_rate_str  = row.get("price_list_rate", "").strip()
        std_rate_str = row.get("standard_rate",   "").strip()

        if not pl_rate_str and not std_rate_str:
            skipped += 1
            continue

        if not frappe.db.exists("Item", item_code):
            error_rows.append({"row": row_num, "item_code": item_code, "error": "Item not found"})
            continue

        try:
            row_changed = False

            if has_pl_col and pl_rate_str != "":
                try:
                    pl_rate = flt(pl_rate_str)
                except Exception:
                    error_rows.append({"row": row_num, "item_code": item_code,
                                       "error": f"Invalid price_list_rate: {pl_rate_str!r}"})
                    continue
                existing = frappe.db.get_value(
                    "Item Price",
                    {"item_code": item_code, "price_list": price_list, **flag_filter},
                    "name",
                )
                if existing:
                    if pl_rate == 0:
                        frappe.delete_doc("Item Price", existing, ignore_permissions=True)
                    else:
                        frappe.db.set_value("Item Price", existing, "price_list_rate", pl_rate)
                elif pl_rate > 0:
                    ip = frappe.new_doc("Item Price")
                    ip.item_code  = item_code
                    ip.price_list = price_list
                    if is_buying:
                        ip.buying = 1; ip.selling = 0
                    else:
                        ip.selling = 1
                    ip.price_list_rate = pl_rate
                    ip.flags.ignore_permissions = True
                    ip.insert()
                row_changed = True

            if update_std and has_std_col and std_rate_str != "":
                try:
                    std_rate = flt(std_rate_str)
                except Exception:
                    error_rows.append({"row": row_num, "item_code": item_code,
                                       "error": f"Invalid standard_rate: {std_rate_str!r}"})
                    continue
                if std_rate >= 0:
                    frappe.db.set_value("Item", item_code, "standard_rate", std_rate)
                    row_changed = True

            if row_changed:
                updated += 1
            else:
                skipped += 1

        except Exception as exc:
            error_rows.append({"row": row_num, "item_code": item_code, "error": str(exc)})

    frappe.db.commit()
    return {
        "updated":    updated,
        "skipped":    skipped,
        "errors":     len(error_rows),
        "error_rows": error_rows[:30],
    }


@frappe.whitelist()
def export_price_list_csv(price_list):
    """Return CSV content of all item prices in the given price list."""
    is_buying = _is_buying_list(price_list)
    ip_flag = "ip.buying = 1" if is_buying else "ip.selling = 1"

    rows = frappe.db.sql(
        f"""
        SELECT
            i.name AS item_code,
            i.item_name,
            COALESCE(i.generic_name, '') AS generic_name,
            COALESCE(i.dosage_form, '')  AS dosage_form,
            COALESCE(i.strength, '')     AS strength,
            i.standard_rate,
            COALESCE(ip.price_list_rate, '') AS price_list_rate
        FROM `tabItem` i
        LEFT JOIN `tabItem Price` ip
            ON ip.item_code = i.name
            AND ip.price_list = %(pl)s
            AND {ip_flag}
        WHERE i.is_medicine = 1 AND i.disabled = 0
        ORDER BY i.item_name ASC
        """,
        {"pl": price_list},
        as_dict=True,
    )

    headers = ["item_code", "item_name", "generic_name", "dosage_form",
               "strength", "standard_rate", "price_list_rate"]
    lines = [",".join(headers)]
    for r in rows:
        lines.append(",".join(
            f'"{str(r.get(h) or "")}"' for h in headers
        ))
    return {"csv": "\n".join(lines), "count": len(rows)}
