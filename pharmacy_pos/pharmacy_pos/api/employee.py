"""
CRUD + login provisioning for Pharmacy Employee master data.

A Pharmacy Employee is the HR-lite record used by the shift team picker
and payroll-from-shift-hours features. It is intentionally separate from
the ERPNext HRM `Employee` doctype to avoid conflicts with HRM/Payroll
setups that may be installed in the same bench.

`make_user` promotes an employee record into a Frappe User so they can
actually log in. Designation is mapped to the right pharmacy role so a
Cashier employee becomes a Cashier user in one click.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt


_MANAGER_ROLES = ("Pharmacy Owner", "Pharmacy Manager", "System Manager")

# designation (lower) → pharmacy role that will be auto-assigned when a User is created
DESIGNATION_ROLE_MAP = {
	"cashier":          "Cashier",
	"pharmacist":       "Pharmacist",
	"picker":           "Picker",
	"reviewer":         "Reviewer",
	"handover":         "Handover Employee",
	"handover employee": "Handover Employee",
	"supervisor":       "Pharmacy Manager",
	"manager":          "Pharmacy Manager",
	"pharmacy manager": "Pharmacy Manager",
	"store manager":    "Store Manager",
	"inventory manager": "Inventory Manager",
	"purchase manager": "Purchase Manager",
	"accountant":       "Accountant",
	"auditor":          "Auditor",
	"owner":            "Pharmacy Owner",
}


def _assert_manager():
	if not any(r in frappe.get_roles() for r in _MANAGER_ROLES):
		frappe.throw(_("Only Pharmacy Manager / Owner can manage employees."),
		             frappe.PermissionError)


@frappe.whitelist()
def list_employees(search="", active_only=1, designation="", page=1, page_size=25):
	"""Paginated employee list used by Employee Management + shift picker."""
	page = max(1, cint(page))
	page_size = min(max(1, cint(page_size)), 200)
	offset = (page - 1) * page_size

	conds = []
	vals = {"lim": page_size, "off": offset}
	if cint(active_only):
		conds.append("e.active = 1")
	if designation:
		conds.append("e.designation = %(des)s")
		vals["des"] = designation
	if search:
		conds.append("(e.employee_name LIKE %(sq)s OR e.employee_code LIKE %(sq)s "
		             "OR e.phone LIKE %(sq)s OR e.cnic LIKE %(sq)s OR e.name LIKE %(sq)s)")
		vals["sq"] = f"%{search}%"

	where = ("WHERE " + " AND ".join(conds)) if conds else ""

	rows = frappe.db.sql(
		f"""SELECT e.name, e.employee_name, e.employee_code, e.designation,
		           e.phone, e.email, e.cnic, e.active, e.joining_date,
		           e.default_shift_type, e.linked_user, e.pay_type,
		           e.hourly_rate, e.salary, e.photo
		    FROM `tabPharmacy Employee` e
		    {where}
		    ORDER BY e.active DESC, e.employee_name ASC
		    LIMIT %(lim)s OFFSET %(off)s""",
		vals, as_dict=True,
	)
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM `tabPharmacy Employee` e {where}", vals,
	)[0][0]
	for r in rows:
		r["joining_date"] = str(r.get("joining_date") or "")
	return {"employees": rows, "total": int(total), "page": page}


@frappe.whitelist()
def get_employee(name):
	"""Return a full employee doc as dict (for the edit modal)."""
	doc = frappe.get_doc("Pharmacy Employee", name).as_dict()
	doc["joining_date"] = str(doc.get("joining_date") or "")
	return doc


@frappe.whitelist()
def save_employee(
	name="",
	employee_name="",
	employee_code="",
	designation="",
	phone="",
	email="",
	cnic="",
	joining_date=None,
	default_shift_type="",
	pay_type="Hourly",
	hourly_rate=0,
	salary=0,
	address="",
	emergency_contact_name="",
	emergency_contact_phone="",
	emergency_contact_relation="",
	photo="",
	notes="",
	active=1,
):
	"""Create or update a Pharmacy Employee record."""
	_assert_manager()
	if not (employee_name or "").strip():
		frappe.throw(_("Full name is required"))

	if name:
		doc = frappe.get_doc("Pharmacy Employee", name)
	else:
		doc = frappe.new_doc("Pharmacy Employee")

	doc.employee_name                = employee_name.strip()
	doc.employee_code                = (employee_code or "").strip() or None
	doc.designation                  = (designation or "").strip()
	doc.phone                        = (phone or "").strip()
	doc.email                        = (email or "").strip().lower() or None
	doc.cnic                         = (cnic or "").strip()
	doc.joining_date                 = joining_date or None
	doc.default_shift_type           = default_shift_type or None
	doc.pay_type                     = (pay_type or "Hourly").strip()
	doc.hourly_rate                  = flt(hourly_rate)
	doc.salary                       = flt(salary)
	doc.address                      = address or ""
	doc.emergency_contact_name       = emergency_contact_name or ""
	doc.emergency_contact_phone      = emergency_contact_phone or ""
	doc.emergency_contact_relation   = emergency_contact_relation or ""
	doc.photo                        = photo or ""
	doc.notes                        = notes or ""
	doc.active                       = cint(active)

	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "employee_name": doc.employee_name}


@frappe.whitelist()
def toggle_active(name):
	"""Flip the active flag without deleting the employee."""
	_assert_manager()
	doc = frappe.get_doc("Pharmacy Employee", name)
	doc.active = 0 if doc.active else 1
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "active": cint(doc.active)}


def _role_for_designation(designation):
	"""Map an employee's designation to the pharmacy role to grant."""
	des = (designation or "").strip().lower()
	return DESIGNATION_ROLE_MAP.get(des, "Cashier")  # safe default


@frappe.whitelist()
def make_user(name, send_welcome=1, role_override=""):
	"""Promote a Pharmacy Employee into a Frappe User.

	- If `email` already belongs to a User, link it and add the mapped role.
	- Otherwise create a new User (System User, enabled) and send the welcome
	  email so the person sets their own password.
	"""
	_assert_manager()
	emp = frappe.get_doc("Pharmacy Employee", name)
	if not (emp.email or "").strip():
		frappe.throw(_("This employee has no email — add one before creating a login."))
	if emp.linked_user:
		frappe.throw(_(f"This employee is already linked to user {emp.linked_user}."))

	email = emp.email.strip().lower()
	role  = (role_override or "").strip() or _role_for_designation(emp.designation)

	if frappe.db.exists("User", email):
		user = frappe.get_doc("User", email)
		existing = {r.role for r in user.roles}
		if role not in existing:
			user.append("roles", {"role": role})
			user.flags.ignore_permissions = True
			user.save()
		emp.db_set("linked_user", user.name)
		frappe.db.commit()
		return {
			"user": user.name,
			"created": False,
			"role_assigned": role,
			"message": f"Linked to existing user {user.name}; role '{role}' ensured.",
		}

	full_name = emp.employee_name.strip()
	parts     = full_name.split(None, 1)

	user = frappe.new_doc("User")
	user.email              = email
	user.first_name         = parts[0]
	user.last_name          = parts[1] if len(parts) > 1 else ""
	user.full_name          = full_name
	user.mobile_no          = emp.phone or ""
	user.enabled            = 1
	user.user_type          = "System User"
	user.send_welcome_email = cint(send_welcome)
	user.language           = "en"
	user.append("roles", {"role": role})
	user.flags.ignore_permissions = True
	user.insert()

	emp.db_set("linked_user", user.name)
	frappe.db.commit()
	return {
		"user": user.name,
		"created": True,
		"role_assigned": role,
		"message": f"User {user.name} created with role '{role}'."
		           + (" Welcome email sent." if cint(send_welcome) else ""),
	}


@frappe.whitelist()
def get_designation_suggestions():
	"""Chip-button choices for the designation field.

	Order matters — rendered left-to-right in the UI.
	"""
	return [
		{"label": "Cashier",             "value": "Cashier"},
		{"label": "Pharmacist",          "value": "Pharmacist"},
		{"label": "Picker",              "value": "Picker"},
		{"label": "Reviewer",            "value": "Reviewer"},
		{"label": "Handover Employee",   "value": "Handover Employee"},
		{"label": "Supervisor",          "value": "Supervisor"},
		{"label": "Store Manager",       "value": "Store Manager"},
		{"label": "Inventory Manager",   "value": "Inventory Manager"},
		{"label": "Purchase Manager",    "value": "Purchase Manager"},
		{"label": "Accountant",          "value": "Accountant"},
		{"label": "Auditor",             "value": "Auditor"},
		{"label": "Pharmacy Manager",    "value": "Pharmacy Manager"},
		{"label": "Pharmacy Owner",      "value": "Pharmacy Owner"},
	]
