import frappe
from frappe import _
from frappe.utils import cint, flt


MANAGER_ROLES = ("Pharmacy Manager", "Pharmacy Owner", "System Manager")


def _can_manage_credit():
	return any(r in frappe.get_roles() for r in MANAGER_ROLES)


@frappe.whitelist()
def create_customer(customer_name, mobile_no="", email_id=""):
	"""Create a new ERPNext Customer and return its details."""
	customer_name = (customer_name or "").strip()
	if not customer_name:
		frappe.throw(_("Customer name is required"))

	existing = frappe.db.get_value("Customer", {"customer_name": customer_name}, "name")
	if existing:
		return {
			"name": existing,
			"customer_name": customer_name,
			"mobile_no": frappe.db.get_value("Customer", existing, "mobile_no") or "",
		}

	doc = frappe.new_doc("Customer")
	doc.customer_name = customer_name
	doc.customer_type = "Individual"
	doc.mobile_no = (mobile_no or "").strip()
	doc.email_id = (email_id or "").strip()
	doc.customer_group = (
		frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
		or "All Customer Groups"
	)
	doc.territory = (
		frappe.db.get_value("Territory", {"is_group": 0}, "name")
		or "All Territories"
	)
	doc.flags.ignore_permissions = True
	doc.insert()
	frappe.db.commit()

	return {
		"name": doc.name,
		"customer_name": doc.customer_name,
		"mobile_no": doc.mobile_no or "",
		"email_id": doc.email_id or "",
	}


@frappe.whitelist()
def get_customers(search="", credit_filter="all", page=1, page_size=20):
	"""List customers with inline credit summary (limit, outstanding, available)."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conds = ["c.disabled = 0"]
	vals = {}
	if search:
		conds.append(
			"(c.customer_name LIKE %(sq)s OR c.name LIKE %(sq)s "
			"OR c.mobile_no LIKE %(sq)s OR c.email_id LIKE %(sq)s)"
		)
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)

	stats_row = frappe.db.sql(
		f"""
		SELECT
		  COUNT(*)                                            AS total_customers,
		  COALESCE(SUM(CASE WHEN out_bal > 0 THEN 1 ELSE 0 END), 0)        AS with_credit,
		  COALESCE(SUM(CASE WHEN credit_limit > 0 AND out_bal > credit_limit
		                    THEN 1 ELSE 0 END), 0)                        AS over_limit,
		  COALESCE(SUM(CASE WHEN out_bal > 0 THEN out_bal ELSE 0 END), 0) AS total_outstanding
		FROM (
		  SELECT
		    c.name,
		    COALESCE(c.ph_credit_limit, 0) AS credit_limit,
		    COALESCE((
		      SELECT SUM(gl.debit - gl.credit)
		      FROM `tabGL Entry` gl
		      WHERE gl.party_type = 'Customer'
		        AND gl.party = c.name
		        AND gl.is_cancelled = 0
		    ), 0) AS out_bal
		  FROM `tabCustomer` c
		  WHERE {where}
		) t
		""",
		vals,
		as_dict=True,
	)
	stats = stats_row[0] if stats_row else {}

	having = ""
	if credit_filter == "with_credit":
		having = "HAVING outstanding > 0"
	elif credit_filter == "over_limit":
		having = "HAVING credit_limit > 0 AND outstanding > credit_limit"

	rows = frappe.db.sql(
		f"""
		SELECT c.name, c.customer_name, c.customer_group, c.customer_type,
		       c.mobile_no, c.email_id, c.territory,
		       COALESCE(c.ph_credit_limit, 0) AS credit_limit,
		       (SELECT COUNT(*) FROM `tabPharmacy Order` po
		        WHERE po.customer_name = c.customer_name AND po.docstatus < 2) AS order_count,
		       (SELECT COALESCE(SUM(po.grand_total), 0) FROM `tabPharmacy Order` po
		        WHERE po.customer_name = c.customer_name
		          AND po.workflow_state = 'Complete') AS total_spent,
		       (SELECT MAX(po.posting_date) FROM `tabPharmacy Order` po
		        WHERE po.customer_name = c.customer_name) AS last_order_date,
		       COALESCE((
		         SELECT SUM(gl.debit - gl.credit)
		         FROM `tabGL Entry` gl
		         WHERE gl.party_type = 'Customer'
		           AND gl.party = c.name
		           AND gl.is_cancelled = 0
		       ), 0) AS outstanding
		FROM `tabCustomer` c
		WHERE {where}
		{having}
		ORDER BY c.customer_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)

	# Compute available_credit per row
	for r in rows:
		r["outstanding"] = flt(r.get("outstanding") or 0)
		r["credit_limit"] = flt(r.get("credit_limit") or 0)
		r["available_credit"] = max(0, r["credit_limit"] - r["outstanding"])
		r["over_limit"] = bool(r["credit_limit"] > 0 and r["outstanding"] > r["credit_limit"])

	# Total count for current filter (ignoring pagination)
	count_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) FROM (
		  SELECT c.name,
		         COALESCE(c.ph_credit_limit, 0) AS credit_limit,
		         COALESCE((
		           SELECT SUM(gl.debit - gl.credit)
		           FROM `tabGL Entry` gl
		           WHERE gl.party_type = 'Customer'
		             AND gl.party = c.name
		             AND gl.is_cancelled = 0
		         ), 0) AS outstanding
		  FROM `tabCustomer` c
		  WHERE {where}
		  {having}
		) t
		""",
		vals,
	)
	total = int(count_row[0][0]) if count_row else 0

	return {
		"customers": rows,
		"total": total,
		"page": page,
		"can_manage_credit": _can_manage_credit(),
		"stats": {
			"total_customers": int(stats.get("total_customers") or 0),
			"with_credit": int(stats.get("with_credit") or 0),
			"over_limit": int(stats.get("over_limit") or 0),
			"total_outstanding": flt(stats.get("total_outstanding") or 0),
		},
	}


@frappe.whitelist()
def update_customer(name, customer_name, mobile_no="", email_id=""):
	"""Update an ERPNext Customer's details."""
	customer_name = (customer_name or "").strip()
	if not customer_name:
		frappe.throw(_("Customer name is required"))

	doc = frappe.get_doc("Customer", name)
	doc.customer_name = customer_name
	doc.mobile_no = (mobile_no or "").strip()
	doc.email_id = (email_id or "").strip()
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "customer_name": doc.customer_name}


@frappe.whitelist()
def toggle_customer_status(name):
	"""Enable or disable a customer."""
	doc = frappe.get_doc("Customer", name)
	doc.disabled = 0 if doc.disabled else 1
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "disabled": doc.disabled}


@frappe.whitelist()
def get_customer_orders(customer_name=None, customer=None, page=1, page_size=20):
	"""Recent Pharmacy Orders for a customer."""
	cn = (customer_name or customer or "").strip()
	if not cn:
		frappe.throw(_("Customer is required"))

	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	# cn may be a Customer.name (ID) or a customer_name string.
	# Resolve the display name if possible.
	display = frappe.db.get_value("Customer", cn, "customer_name") or cn

	rows = frappe.db.sql(
		"""
		SELECT name, posting_date, posting_time, grand_total, payment_method,
		       workflow_state, cashier
		FROM `tabPharmacy Order`
		WHERE customer_name = %(cn)s AND docstatus < 2
		ORDER BY posting_date DESC, posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{"cn": display, "lim": page_size, "off": offset},
		as_dict=True,
	)
	total = frappe.db.sql(
		"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE customer_name = %(cn)s AND docstatus < 2",
		{"cn": display},
	)[0][0]
	return {"orders": rows, "total": int(total)}


@frappe.whitelist()
def get_customer_credit_detail(name):
	"""Full credit details for a single customer."""
	doc = frappe.get_doc("Customer", name)
	credit_limit = flt(getattr(doc, "ph_credit_limit", 0))

	try:
		outstanding_row = frappe.db.sql(
			"""SELECT COALESCE(SUM(debit - credit), 0) AS outstanding
			FROM `tabGL Entry`
			WHERE party_type = 'Customer' AND party = %(name)s AND is_cancelled = 0""",
			{"name": name},
		)[0]
		outstanding = flt(outstanding_row[0]) if outstanding_row else 0
	except Exception:
		outstanding = 0

	available_credit = max(0, credit_limit - outstanding)

	return {
		"name": doc.name,
		"customer_name": doc.customer_name,
		"customer_group": doc.customer_group or "",
		"mobile_no": doc.mobile_no or "",
		"email_id": doc.email_id or "",
		"credit_limit": credit_limit,
		"outstanding": outstanding,
		"available_credit": available_credit,
		"can_manage_credit": _can_manage_credit(),
	}


@frappe.whitelist()
def set_credit_limit(name, credit_limit):
	"""Set the pharmacy credit limit for a customer."""
	if not _can_manage_credit():
		frappe.throw(
			_("Only Pharmacy Manager or Pharmacy Owner can set credit limits"),
			frappe.PermissionError,
		)

	limit = flt(credit_limit)
	if limit < 0:
		frappe.throw(_("Credit limit cannot be negative"))

	doc = frappe.get_doc("Customer", name)
	doc.ph_credit_limit = limit
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "credit_limit": flt(doc.ph_credit_limit)}


@frappe.whitelist()
def get_customer_credit_history(customer_name=None, customer=None, page=1, page_size=20):
	"""GL-level credit transaction history for a customer."""
	cn = (customer_name or customer or "").strip()
	if not cn:
		frappe.throw(_("Customer is required"))

	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	try:
		rows = frappe.db.sql(
			"""SELECT gl.posting_date, gl.voucher_type, gl.voucher_no,
			          gl.debit, gl.credit,
			          (gl.debit - gl.credit) AS net,
			          gl.remarks
			FROM `tabGL Entry` gl
			WHERE gl.party_type = 'Customer' AND gl.party = %(name)s AND gl.is_cancelled = 0
			ORDER BY gl.posting_date DESC, gl.creation DESC
			LIMIT %(lim)s OFFSET %(off)s""",
			{"name": cn, "lim": page_size, "off": offset},
			as_dict=True,
		)
		total = frappe.db.sql(
			"""SELECT COUNT(*) FROM `tabGL Entry`
			WHERE party_type = 'Customer' AND party = %(name)s AND is_cancelled = 0""",
			{"name": cn},
		)[0][0]
	except Exception:
		rows = []
		total = 0

	return {"transactions": rows, "total": int(total), "page": page}
