import frappe
from frappe import _
from frappe.utils import cint, flt


@frappe.whitelist()
def create_customer(customer_name, mobile_no=""):
	"""Create a new ERPNext Customer and return its details."""
	customer_name = (customer_name or "").strip()
	if not customer_name:
		frappe.throw(_("Customer name is required"))

	# Prevent duplicates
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
	}


@frappe.whitelist()
def get_customers(search="", page=1, page_size=20):
	"""List ERPNext customers."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	conds = ["c.disabled = 0"]
	vals = {}
	if search:
		conds.append("(c.customer_name LIKE %(sq)s OR c.name LIKE %(sq)s OR c.mobile_no LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabCustomer` c WHERE {where}", vals
	)[0][0]

	rows = frappe.db.sql(
		f"""
		SELECT c.name, c.customer_name, c.customer_group, c.customer_type,
		       c.mobile_no, c.email_id, c.territory,
		       (SELECT COUNT(*) FROM `tabPharmacy Order` po
		        WHERE po.customer_name = c.customer_name AND po.workflow_state = 'Complete') AS order_count
		FROM `tabCustomer` c
		WHERE {where}
		ORDER BY c.customer_name ASC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{**vals, "lim": page_size, "off": offset},
		as_dict=True,
	)
	return {"customers": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_customer_credit(search="", page=1, page_size=20):
	"""Customers with outstanding credit balances."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 100)
	offset = (page - 1) * page_size

	company = frappe.defaults.get_global_default("company") or ""

	conds = ["c.disabled = 0"]
	vals = {}
	if search:
		conds.append("(c.customer_name LIKE %(sq)s OR c.name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = " AND ".join(conds)

	try:
		rows = frappe.db.sql(
			f"""
			SELECT c.name, c.customer_name, c.customer_group, c.mobile_no,
			       COALESCE(SUM(gl.debit - gl.credit), 0) AS outstanding
			FROM `tabCustomer` c
			LEFT JOIN `tabGL Entry` gl
			  ON gl.party_type = 'Customer'
			 AND gl.party = c.name
			 AND gl.is_cancelled = 0
			WHERE {where}
			GROUP BY c.name
			ORDER BY outstanding DESC
			LIMIT %(lim)s OFFSET %(off)s
			""",
			{**vals, "lim": page_size, "off": offset},
			as_dict=True,
		)
		total = frappe.db.sql(
			f"SELECT COUNT(*) FROM `tabCustomer` c WHERE {where}", vals
		)[0][0]
	except Exception:
		rows = []
		total = 0

	return {"customers": rows, "total": int(total), "page": page}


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
def get_customer_orders(customer_name, page=1, page_size=10):
	"""Recent Pharmacy Orders for a customer."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 50)
	offset = (page - 1) * page_size

	rows = frappe.db.sql(
		"""
		SELECT name, posting_date, grand_total, payment_method,
		       workflow_state, cashier
		FROM `tabPharmacy Order`
		WHERE customer_name = %(cn)s AND docstatus < 2
		ORDER BY posting_date DESC, posting_time DESC
		LIMIT %(lim)s OFFSET %(off)s
		""",
		{"cn": customer_name, "lim": page_size, "off": offset},
		as_dict=True,
	)
	total = frappe.db.sql(
		"SELECT COUNT(*) FROM `tabPharmacy Order` WHERE customer_name = %(cn)s AND docstatus < 2",
		{"cn": customer_name},
	)[0][0]
	return {"orders": rows, "total": int(total)}


@frappe.whitelist()
def get_customer_credit_detail(name):
	"""Full credit details for a single customer."""
	doc = frappe.get_doc("Customer", name)
	credit_limit = flt(getattr(doc, "ph_credit_limit", 0))

	# Outstanding from GL entries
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
		"mobile_no": doc.mobile_no or "",
		"email_id": doc.email_id or "",
		"credit_limit": credit_limit,
		"outstanding": outstanding,
		"available_credit": available_credit,
	}


@frappe.whitelist()
def set_credit_limit(name, credit_limit):
	"""Set the pharmacy credit limit for a customer."""
	roles = frappe.get_roles()
	if not any(r in roles for r in ("Pharmacy Manager", "Pharmacy Owner", "System Manager")):
		frappe.throw("Only Pharmacy Manager or Pharmacy Owner can set credit limits", frappe.PermissionError)

	doc = frappe.get_doc("Customer", name)
	doc.ph_credit_limit = flt(credit_limit)
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "credit_limit": flt(doc.ph_credit_limit)}


@frappe.whitelist()
def get_customer_credit_history(customer_name, page=1, page_size=20):
	"""GL-level credit transaction history for a customer."""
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
			{"name": customer_name, "lim": page_size, "off": offset},
			as_dict=True,
		)
		total = frappe.db.sql(
			"""SELECT COUNT(*) FROM `tabGL Entry`
            WHERE party_type = 'Customer' AND party = %(name)s AND is_cancelled = 0""",
			{"name": customer_name},
		)[0][0]
	except Exception:
		rows = []
		total = 0

	return {"transactions": rows, "total": int(total), "page": page}
