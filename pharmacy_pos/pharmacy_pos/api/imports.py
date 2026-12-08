"""
Pharmacy POS Import Center.

Export CSV templates and seed data, upload CSVs, and run queue-based imports
for Item (medicines), Supplier, Customer and Item Price.

Each submitted import becomes a *Job*: a JSON file under
    sites/<site>/private/files/pharmacy_import_jobs/<id>.json
with a sibling .csv (source) and .errors.csv (per-row errors). The job is
enqueued on Frappe's long queue; the worker processes rows in chunks of 100,
commits after each chunk, and writes progress back to the JSON so the UI can
poll it.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, get_site_path, now_datetime


# --------------------------------------------------------------------------- #
# Config / registry                                                           #
# --------------------------------------------------------------------------- #

ADMIN_ROLES = {"System Manager", "Pharmacy Owner", "Pharmacy Manager"}
CHUNK_SIZE = 100
MAX_ERRORS_INLINE = 25
JOBS_DIR_NAME = "pharmacy_import_jobs"


# A field spec:
#   name       -> column name in the CSV
#   required   -> must be present on every row
#   label      -> user-friendly description
#   kind       -> text|int|bool|float|date — used for coercion
#   example    -> example value for the template
RESOURCES: dict[str, dict] = {
    "Item": {
        "label":       "Medicines (Item)",
        "doctype":     "Item",
        "key_field":   "item_code",
        "description": "Pharmacy medicines. Upsert key is item_code.",
        "fields": [
            {"name": "item_code",            "required": True,  "kind": "text",  "example": "PARA-500"},
            {"name": "item_name",            "required": True,  "kind": "text",  "example": "Panadol 500mg"},
            {"name": "item_group",           "required": False, "kind": "text",  "example": "Products",
             "default": "Products",
             "help": "Must already exist in Item Group. Defaults to 'Products' for new items."},
            {"name": "stock_uom",            "required": False, "kind": "text",  "example": "Nos",
             "default": "Nos", "help": "Must exist in UOM."},
            {"name": "generic_name",         "required": False, "kind": "text",  "example": "Paracetamol"},
            {"name": "salt_composition",     "required": False, "kind": "text",  "example": "Paracetamol 500mg"},
            {"name": "strength",             "required": False, "kind": "text",  "example": "500mg"},
            {"name": "dosage_form",          "required": False, "kind": "text",  "example": "Tablet"},
            {"name": "manufacturer",         "required": False, "kind": "text",  "example": "GlaxoSmithKline"},
            {"name": "drug_registration_no", "required": False, "kind": "text",  "example": "REG-12345"},
            {"name": "atc_code",             "required": False, "kind": "text",  "example": "N02BE01"},
            {"name": "storage_condition",    "required": False, "kind": "text",  "example": "Room Temperature"},
            {"name": "pack_size",            "required": False, "kind": "text",  "example": "10 tablets/strip"},
            {"name": "standard_rate",        "required": False, "kind": "float", "example": "25.00"},
            {"name": "is_otc",               "required": False, "kind": "bool",  "example": "1"},
            {"name": "requires_prescription","required": False, "kind": "bool",  "example": "0"},
            {"name": "controlled_substance", "required": False, "kind": "bool",  "example": "0"},
        ],
    },
    "Supplier": {
        "label":       "Suppliers",
        "doctype":     "Supplier",
        "key_field":   "supplier_name",
        "description": "Purchase suppliers. Upsert key is supplier_name (matches Supplier.name).",
        "fields": [
            {"name": "supplier_name",     "required": True,  "kind": "text",  "example": "Acme Pharma Ltd."},
            {"name": "supplier_group",    "required": False, "kind": "text",  "example": "All Supplier Groups",
             "default": "All Supplier Groups",
             "help": "Must already exist in Supplier Group."},
            {"name": "supplier_type",     "required": False, "kind": "text",  "example": "Company",
             "default": "Company", "help": "Company or Individual."},
            {"name": "mobile_no",         "required": False, "kind": "text",  "example": "03001234567"},
            {"name": "email_id",          "required": False, "kind": "text",  "example": "sales@acme.example"},
            {"name": "country",           "required": False, "kind": "text",  "example": "Pakistan"},
            {"name": "tax_id",            "required": False, "kind": "text",  "example": "NTN-1234567"},
            {"name": "default_currency",  "required": False, "kind": "text",  "example": "PKR"},
        ],
    },
    "Customer": {
        "label":       "Customers",
        "doctype":     "Customer",
        "key_field":   "customer_name",
        "description": "POS customers. Upsert key is customer_name.",
        "fields": [
            {"name": "customer_name",     "required": True,  "kind": "text",  "example": "Walk-in Patient"},
            {"name": "customer_group",    "required": False, "kind": "text",  "example": "All Customer Groups",
             "default": "All Customer Groups", "help": "Must exist in Customer Group."},
            {"name": "customer_type",     "required": False, "kind": "text",  "example": "Individual",
             "default": "Individual", "help": "Individual or Company."},
            {"name": "territory",         "required": False, "kind": "text",  "example": "All Territories",
             "default": "All Territories"},
            {"name": "mobile_no",         "required": False, "kind": "text",  "example": "03001234567"},
            {"name": "email_id",          "required": False, "kind": "text",  "example": "patient@example.com"},
            {"name": "tax_id",            "required": False, "kind": "text",  "example": ""},
            {"name": "default_currency",  "required": False, "kind": "text",  "example": "PKR"},
            {"name": "default_price_list","required": False, "kind": "text",  "example": "Standard Selling"},
        ],
    },
    "Item Price": {
        "label":       "Price List Entries (Item Price)",
        "doctype":     "Item Price",
        "key_field":   "(price_list, item_code, uom)",
        "description": "Prices for items in a Price List. Upsert key is (price_list, item_code, uom).",
        "fields": [
            {"name": "price_list",       "required": True,  "kind": "text",  "example": "Standard Selling",
             "help": "Must already exist in Price List."},
            {"name": "item_code",        "required": True,  "kind": "text",  "example": "PARA-500"},
            {"name": "price_list_rate",  "required": True,  "kind": "float", "example": "25.00"},
            {"name": "uom",              "required": False, "kind": "text",  "example": "Nos"},
            {"name": "valid_from",       "required": False, "kind": "date",  "example": "2026-01-01"},
            {"name": "valid_upto",       "required": False, "kind": "date",  "example": "2026-12-31"},
            {"name": "currency",         "required": False, "kind": "text",  "example": "PKR"},
        ],
    },
}


# --------------------------------------------------------------------------- #
# Guards / helpers                                                            #
# --------------------------------------------------------------------------- #


def _require_admin() -> None:
    roles = set(frappe.get_roles(frappe.session.user))
    if not (ADMIN_ROLES & roles):
        frappe.throw(_("You do not have access to the Import Center."), frappe.PermissionError)


def _resource(name: str) -> dict:
    if name not in RESOURCES:
        frappe.throw(_("Unknown resource: {0}").format(name))
    return RESOURCES[name]


def _jobs_dir() -> Path:
    p = Path(get_site_path("private", "files", JOBS_DIR_NAME))
    p.mkdir(parents=True, exist_ok=True)
    return p


_JOB_ID_RE = re.compile(r"^IMP-\d{8}-[0-9a-f]{8}$")


def _new_job_id() -> str:
    return f"IMP-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def _safe_job_id(job_id: str) -> str:
    if not job_id or not _JOB_ID_RE.match(job_id):
        frappe.throw(_("Invalid job id."))
    return job_id


def _job_paths(job_id: str) -> dict[str, Path]:
    d = _jobs_dir()
    return {
        "dir":    d,
        "json":   d / f"{job_id}.json",
        "csv":    d / f"{job_id}.csv",
        "errors": d / f"{job_id}.errors.csv",
    }


def _save_job(job: dict) -> None:
    p = _job_paths(job["id"])["json"]
    p.write_text(json.dumps(job, indent=2, default=str))


def _load_job(job_id: str) -> dict:
    p = _job_paths(job_id)["json"]
    if not p.exists():
        frappe.throw(_("Job not found: {0}").format(job_id))
    return json.loads(p.read_text())


def _parse_csv(text: str) -> tuple[list[str], list[dict]]:
    text = (text or "").lstrip("﻿")  # strip BOM
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or [])]
    rows = []
    for raw in reader:
        rows.append({(k or "").strip(): (v or "").strip() for k, v in raw.items()})
    return headers, rows


def _coerce(value: str, kind: str) -> Any:
    if value is None or value == "":
        return None
    if kind == "int":
        return cint(value)
    if kind == "bool":
        return 1 if str(value).strip().lower() in ("1", "true", "yes", "y", "on") else 0
    if kind == "float":
        return flt(value)
    if kind == "date":
        return value  # Frappe parses on save
    return str(value)


def _validate_row(row: dict, fields: list[dict]) -> list[str]:
    errs = []
    present = {k: v for k, v in row.items() if v not in (None, "")}
    for f in fields:
        if f.get("required") and not present.get(f["name"]):
            errs.append(f"Missing required field: {f['name']}")
        kind = f.get("kind")
        v = present.get(f["name"])
        if v is None:
            continue
        try:
            if kind == "int":
                int(v)
            elif kind == "float":
                float(v)
            elif kind == "bool":
                if str(v).strip().lower() not in ("0", "1", "true", "false", "yes", "no", "y", "n", "on", "off"):
                    errs.append(f"{f['name']}: expected boolean (0/1/true/false)")
        except (TypeError, ValueError):
            errs.append(f"{f['name']}: expected {kind}")
    return errs


# --------------------------------------------------------------------------- #
# Resources / templates / export                                              #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def list_resources():
    """Return available import resources with their field spec (for Help panel)."""
    _require_admin()
    out = []
    for key, r in RESOURCES.items():
        out.append({
            "key":         key,
            "label":       r["label"],
            "doctype":     r["doctype"],
            "key_field":   r["key_field"],
            "description": r["description"],
            "fields":      r["fields"],
        })
    return out


@frappe.whitelist()
def download_template(resource):
    """Return a CSV template file for the chosen resource."""
    _require_admin()
    r = _resource(resource)
    headers = [f["name"] for f in r["fields"]]
    example = [f.get("example", "") for f in r["fields"]]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    w.writerow(example)
    _send_csv_download(f"{resource.lower().replace(' ', '_')}_template.csv", buf.getvalue())


@frappe.whitelist()
def export_data(resource, limit=5000):
    """Export current records of this resource as CSV."""
    _require_admin()
    r = _resource(resource)
    fields = [f["name"] for f in r["fields"]]

    try:
        limit = int(limit or 5000)
    except (TypeError, ValueError):
        limit = 5000
    limit = max(1, min(limit, 50000))

    # Item: only medicines
    filters = {}
    if resource == "Item":
        filters = {"is_medicine": 1}

    # Frappe strips custom fields that don't exist on the doctype — that's fine.
    # We request the exported fields as-is so missing fields become empty strings.
    try:
        rows = frappe.get_all(
            r["doctype"],
            filters=filters,
            fields=["name"] + fields,
            limit_page_length=limit,
            order_by="modified desc",
        )
    except Exception:
        # Some fields may not exist on all Frappe versions; fall back to a tolerant query.
        rows = frappe.get_all(r["doctype"], filters=filters, fields=["name"], limit_page_length=limit)
        for row in rows:
            try:
                doc = frappe.get_doc(r["doctype"], row["name"])
                for f in fields:
                    row[f] = getattr(doc, f, "") or ""
            except Exception:
                pass

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(fields)
    for row in rows:
        w.writerow([_stringify(row.get(f, "")) for f in fields])

    _send_csv_download(
        f"{resource.lower().replace(' ', '_')}_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        buf.getvalue(),
    )


def _stringify(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return str(v)
    return str(v)


def _send_csv_download(filename: str, content: str) -> None:
    frappe.local.response.filename = filename
    frappe.local.response.filecontent = content.encode("utf-8-sig")  # BOM for Excel
    frappe.local.response.type = "download"


# --------------------------------------------------------------------------- #
# Preview                                                                     #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def preview_csv(resource, csv_text, max_rows=10):
    """Parse the CSV, validate column names and first N rows. No DB writes."""
    _require_admin()
    r = _resource(resource)
    try:
        max_rows = max(1, min(int(max_rows), 50))
    except (TypeError, ValueError):
        max_rows = 10

    try:
        headers, rows = _parse_csv(csv_text)
    except Exception as e:
        frappe.throw(_("Could not parse CSV: {0}").format(str(e)))

    expected = {f["name"] for f in r["fields"]}
    missing_cols = [f["name"] for f in r["fields"] if f.get("required") and f["name"] not in headers]
    unknown_cols = [h for h in headers if h not in expected]

    sample = []
    row_errors = []
    for i, row in enumerate(rows[:max_rows], start=2):
        errs = _validate_row(row, r["fields"])
        sample.append({
            "row":    i,
            "data":   row,
            "errors": errs,
        })
        if errs:
            row_errors.append({"row": i, "errors": errs})

    return {
        "headers":        headers,
        "expected":       [f["name"] for f in r["fields"]],
        "missing_cols":   missing_cols,
        "unknown_cols":   unknown_cols,
        "total_rows":     len(rows),
        "sample":         sample,
        "row_errors":     row_errors,
        "resource_label": r["label"],
    }


# --------------------------------------------------------------------------- #
# Submit → enqueue                                                            #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def submit_import(resource, csv_text, mode="upsert", skip_errors=1):
    """Persist the CSV, create a job record, and enqueue the background worker."""
    _require_admin()
    r = _resource(resource)

    mode = (mode or "upsert").lower()
    if mode not in ("upsert", "insert"):
        frappe.throw(_("Mode must be 'insert' or 'upsert'."))

    try:
        headers, rows = _parse_csv(csv_text)
    except Exception as e:
        frappe.throw(_("Could not parse CSV: {0}").format(str(e)))
    if not rows:
        frappe.throw(_("CSV is empty."))

    missing = [f["name"] for f in r["fields"] if f.get("required") and f["name"] not in headers]
    if missing:
        frappe.throw(_("Missing required columns: {0}").format(", ".join(missing)))

    job_id = _new_job_id()
    paths = _job_paths(job_id)

    # Persist raw CSV for audit and worker consumption.
    paths["csv"].write_text(csv_text or "", encoding="utf-8")

    job = {
        "id":             job_id,
        "resource":       resource,
        "resource_label": r["label"],
        "mode":           mode,
        "skip_errors":    bool(cint(skip_errors)),
        "status":         "Queued",
        "total_rows":     len(rows),
        "processed_rows": 0,
        "created":        0,
        "updated":        0,
        "skipped":        0,
        "failed":         0,
        "errors":         [],
        "error_file":     None,
        "created_at":     now_datetime().isoformat(),
        "started_at":     None,
        "finished_at":    None,
        "user":           frappe.session.user,
        "csv_file":       str(paths["csv"]),
    }
    _save_job(job)

    frappe.enqueue(
        "pharmacy_pos.pharmacy_pos.api.imports._run_import_job",
        queue="long",
        timeout=3600,
        job_name=f"pharma_import_{job_id}",
        job_id=job_id,
    )
    return {"job_id": job_id, "status": "Queued", "total_rows": len(rows)}


def _run_import_job(job_id: str) -> None:
    """Background worker entrypoint."""
    paths = _job_paths(job_id)
    if not paths["json"].exists() or not paths["csv"].exists():
        return

    job = json.loads(paths["json"].read_text())
    job["status"] = "Running"
    job["started_at"] = now_datetime().isoformat()
    _save_job(job)

    r = RESOURCES.get(job["resource"])
    if not r:
        job["status"] = "Failed"
        job["errors"].append({"row": 0, "error": f"Unknown resource {job['resource']}"})
        job["finished_at"] = now_datetime().isoformat()
        _save_job(job)
        return

    processor = _PROCESSORS[job["resource"]]

    headers, rows = _parse_csv(paths["csv"].read_text(encoding="utf-8"))
    error_rows: list[dict] = []
    created = updated = skipped = failed = 0
    skip_errors = bool(job.get("skip_errors", True))

    for i, row in enumerate(rows, start=2):  # start=2 → row 1 is header
        try:
            row_errs = _validate_row(row, r["fields"])
            if row_errs:
                failed += 1
                error_rows.append({"row": i, "error": "; ".join(row_errs), "data": row})
                if not skip_errors:
                    raise frappe.ValidationError("; ".join(row_errs))
            else:
                res = processor(row, mode=job["mode"])
                if res == "created":
                    created += 1
                elif res == "updated":
                    updated += 1
                elif res == "skipped":
                    skipped += 1
        except Exception as e:
            failed += 1
            error_rows.append({"row": i, "error": str(e), "data": row})
            frappe.db.rollback()
            if not skip_errors:
                break

        # Commit per chunk so progress persists on long runs.
        if i % CHUNK_SIZE == 0:
            frappe.db.commit()
            job["processed_rows"] = i - 1
            job["created"] = created
            job["updated"] = updated
            job["skipped"] = skipped
            job["failed"] = failed
            job["errors"] = error_rows[-MAX_ERRORS_INLINE:]
            _save_job(job)

    frappe.db.commit()

    job["processed_rows"] = len(rows)
    job["created"] = created
    job["updated"] = updated
    job["skipped"] = skipped
    job["failed"] = failed

    if error_rows:
        _write_error_file(paths["errors"], r["fields"], error_rows)
        job["error_file"] = str(paths["errors"])

    job["errors"] = error_rows[-MAX_ERRORS_INLINE:]
    job["finished_at"] = now_datetime().isoformat()
    if failed and (created or updated):
        job["status"] = "Partial"
    elif failed and not (created or updated):
        job["status"] = "Failed"
    else:
        job["status"] = "Completed"
    _save_job(job)

    try:
        frappe.publish_realtime(
            event="pharmacy_import_done",
            message={"job_id": job_id, "status": job["status"]},
            user=job.get("user"),
        )
    except Exception:
        pass


def _write_error_file(path: Path, fields: list[dict], error_rows: list[dict]) -> None:
    cols = ["row", "error"] + [f["name"] for f in fields]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for er in error_rows:
        d = er.get("data", {}) or {}
        w.writerow([er.get("row", ""), er.get("error", "")] + [d.get(f["name"], "") for f in fields])
    path.write_text(buf.getvalue(), encoding="utf-8-sig")


# --------------------------------------------------------------------------- #
# Row processors                                                              #
# --------------------------------------------------------------------------- #


def _apply_optional(doc, row: dict, fields: list[dict], exclude: set[str]) -> None:
    for f in fields:
        if f["name"] in exclude:
            continue
        v = row.get(f["name"])
        if v in (None, ""):
            continue
        setattr(doc, f["name"], _coerce(v, f.get("kind", "text")))


def _process_item(row: dict, mode: str = "upsert") -> str:
    code = row["item_code"].strip()
    exists = frappe.db.exists("Item", code)
    if exists and mode == "insert":
        return "skipped"

    if exists:
        doc = frappe.get_doc("Item", code)
        action = "updated"
    else:
        doc = frappe.new_doc("Item")
        doc.item_code  = code
        doc.item_group = row.get("item_group") or "Products"
        doc.stock_uom  = row.get("stock_uom") or "Nos"
        doc.is_stock_item = 1
        doc.is_medicine = 1
        action = "created"

    doc.item_name = row["item_name"]
    if hasattr(doc, "is_medicine"):
        doc.is_medicine = 1

    _apply_optional(
        doc,
        row,
        RESOURCES["Item"]["fields"],
        exclude={"item_code", "item_name", "item_group", "stock_uom"},
    )

    if row.get("item_group"):
        doc.item_group = row["item_group"]
    if row.get("stock_uom") and not exists:
        doc.stock_uom = row["stock_uom"]

    doc.flags.ignore_permissions = True
    if action == "created":
        doc.insert()
    else:
        doc.save()
    return action


def _process_supplier(row: dict, mode: str = "upsert") -> str:
    name = row["supplier_name"].strip()
    exists = frappe.db.exists("Supplier", {"supplier_name": name})
    if exists and mode == "insert":
        return "skipped"

    if exists:
        doc = frappe.get_doc("Supplier", exists if isinstance(exists, str) else exists[0][0])
        action = "updated"
    else:
        doc = frappe.new_doc("Supplier")
        doc.supplier_name  = name
        doc.supplier_group = row.get("supplier_group") or "All Supplier Groups"
        doc.supplier_type  = row.get("supplier_type")  or "Company"
        action = "created"

    _apply_optional(doc, row, RESOURCES["Supplier"]["fields"], exclude={"supplier_name"})
    doc.flags.ignore_permissions = True
    if action == "created":
        doc.insert()
    else:
        doc.save()
    return action


def _process_customer(row: dict, mode: str = "upsert") -> str:
    name = row["customer_name"].strip()
    exists = frappe.db.exists("Customer", {"customer_name": name})
    if exists and mode == "insert":
        return "skipped"

    if exists:
        doc = frappe.get_doc("Customer", exists if isinstance(exists, str) else exists[0][0])
        action = "updated"
    else:
        doc = frappe.new_doc("Customer")
        doc.customer_name  = name
        doc.customer_group = row.get("customer_group") or "All Customer Groups"
        doc.customer_type  = row.get("customer_type")  or "Individual"
        doc.territory      = row.get("territory")      or "All Territories"
        action = "created"

    _apply_optional(doc, row, RESOURCES["Customer"]["fields"], exclude={"customer_name"})
    doc.flags.ignore_permissions = True
    if action == "created":
        doc.insert()
    else:
        doc.save()
    return action


def _process_item_price(row: dict, mode: str = "upsert") -> str:
    price_list = row["price_list"].strip()
    item_code  = row["item_code"].strip()
    uom        = (row.get("uom") or "").strip() or None

    if not frappe.db.exists("Price List", price_list):
        raise frappe.ValidationError(f"Price List '{price_list}' does not exist.")
    if not frappe.db.exists("Item", item_code):
        raise frappe.ValidationError(f"Item '{item_code}' does not exist.")

    filters = {"price_list": price_list, "item_code": item_code}
    if uom:
        filters["uom"] = uom
    existing = frappe.db.get_value("Item Price", filters, "name")

    if existing and mode == "insert":
        return "skipped"

    if existing:
        doc = frappe.get_doc("Item Price", existing)
        action = "updated"
    else:
        doc = frappe.new_doc("Item Price")
        doc.price_list = price_list
        doc.item_code  = item_code
        if uom:
            doc.uom = uom
        action = "created"

    doc.price_list_rate = flt(row["price_list_rate"])
    if row.get("valid_from"):
        doc.valid_from = row["valid_from"]
    if row.get("valid_upto"):
        doc.valid_upto = row["valid_upto"]
    if row.get("currency"):
        doc.currency = row["currency"]

    # Honor ERPNext selling/buying: default from Price List settings.
    pl = frappe.get_cached_doc("Price List", price_list)
    doc.selling = pl.selling
    doc.buying  = pl.buying

    doc.flags.ignore_permissions = True
    if action == "created":
        doc.insert()
    else:
        doc.save()
    return action


_PROCESSORS = {
    "Item":        _process_item,
    "Supplier":    _process_supplier,
    "Customer":    _process_customer,
    "Item Price":  _process_item_price,
}


# --------------------------------------------------------------------------- #
# Jobs: list / get / delete / error download                                  #
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def list_jobs(limit=30):
    """Return recent jobs (newest first) with a compact view."""
    _require_admin()
    try:
        limit = max(1, min(int(limit or 30), 200))
    except (TypeError, ValueError):
        limit = 30

    out = []
    for p in sorted(_jobs_dir().glob("IMP-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
        try:
            j = json.loads(p.read_text())
        except Exception:
            continue
        out.append({
            "id":             j.get("id"),
            "resource":       j.get("resource"),
            "resource_label": j.get("resource_label"),
            "mode":           j.get("mode"),
            "status":         j.get("status"),
            "total_rows":     j.get("total_rows", 0),
            "processed_rows": j.get("processed_rows", 0),
            "created":        j.get("created", 0),
            "updated":        j.get("updated", 0),
            "skipped":        j.get("skipped", 0),
            "failed":         j.get("failed", 0),
            "created_at":     j.get("created_at"),
            "started_at":     j.get("started_at"),
            "finished_at":    j.get("finished_at"),
            "user":           j.get("user"),
            "has_error_file": bool(j.get("error_file")),
        })
    return {"jobs": out}


@frappe.whitelist()
def get_job(job_id):
    _require_admin()
    job_id = _safe_job_id(job_id)
    return _load_job(job_id)


@frappe.whitelist()
def delete_job(job_id):
    _require_admin()
    job_id = _safe_job_id(job_id)
    removed = []
    for p in _job_paths(job_id).values():
        if isinstance(p, Path) and p.is_file():
            p.unlink()
            removed.append(p.name)
    return {"removed": removed}


@frappe.whitelist()
def download_error_file(job_id):
    _require_admin()
    job_id = _safe_job_id(job_id)
    path = _job_paths(job_id)["errors"]
    if not path.exists():
        frappe.throw(_("No error file for this job."))
    frappe.local.response.filename = f"{job_id}-errors.csv"
    frappe.local.response.filecontent = path.read_bytes()
    frappe.local.response.type = "download"


@frappe.whitelist()
def download_source(job_id):
    _require_admin()
    job_id = _safe_job_id(job_id)
    path = _job_paths(job_id)["csv"]
    if not path.exists():
        frappe.throw(_("Source CSV missing for this job."))
    frappe.local.response.filename = f"{job_id}-source.csv"
    frappe.local.response.filecontent = path.read_bytes()
    frappe.local.response.type = "download"
