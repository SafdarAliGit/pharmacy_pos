"""
CRUD for Pharmacy Shift Type master data.

The pharmacy portal's Shift Management page uses these endpoints to list,
create, update, and toggle shift types (Morning / Evening / Night etc.).
Shift types are referenced from Pharmacy Shift.shift_type and used as the
"schedule" that working hours are compared against on close.
"""

import frappe
from frappe import _
from frappe.utils import cint, now_datetime


_MANAGER_ROLES = ("Pharmacy Owner", "Pharmacy Manager", "System Manager")


def _assert_manager():
	if not any(r in frappe.get_roles() for r in _MANAGER_ROLES):
		frappe.throw(_("Only Pharmacy Manager / Owner can manage shift types."),
		             frappe.PermissionError)


def _fmt_time(val):
	"""Return a zero-padded 'HH:MM:SS' string, or '' for falsy input.

	Frappe time fields come back as datetime.timedelta — and str(timedelta)
	drops the leading zero on single-digit hours ('8:00:00' instead of
	'08:00:00'). The HTML <input type="time"> needs the padded form, so we
	normalize here before sending over the wire.
	"""
	if val is None or val == "":
		return ""
	try:
		import datetime
		if isinstance(val, datetime.timedelta):
			total = int(val.total_seconds())
			h, rem = divmod(total, 3600)
			m, s = divmod(rem, 60)
			return f"{h:02d}:{m:02d}:{s:02d}"
		if isinstance(val, datetime.time):
			return val.strftime("%H:%M:%S")
	except Exception:
		pass
	s = str(val).strip()
	# Pad hour if needed: "8:00:00" → "08:00:00"
	import re
	m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
	if m:
		h, mm, ss = m.group(1), m.group(2), m.group(3) or "00"
		return f"{int(h):02d}:{mm}:{ss}"
	return s


@frappe.whitelist()
def list_shift_types(include_disabled=0, with_server_time=0):
	"""Return all shift types ordered by start_time. Read-only for any role.

	When `with_server_time=1`, returns `{"shift_types": [...], "server_now": "..."}`
	so the client can compute the current-shift match against authoritative
	server time (never trust the browser clock for scheduling).
	"""
	filters = {} if cint(include_disabled) else {"enabled": 1}
	rows = frappe.get_all(
		"Pharmacy Shift Type",
		filters=filters,
		fields=[
			"name", "shift_name", "start_time", "end_time",
			"days_of_week", "max_employees",
			"grace_period_minutes", "early_grace_min", "late_grace_min",
			"color", "enabled", "notes",
		],
		order_by="start_time asc",
	)
	for r in rows:
		r["start_time"] = _fmt_time(r.get("start_time"))
		r["end_time"] = _fmt_time(r.get("end_time"))
		r["days_of_week"] = r.get("days_of_week") or ""
		r["early_grace_min"] = cint(r.get("early_grace_min"))
		r["late_grace_min"] = cint(r.get("late_grace_min"))

	if cint(with_server_time):
		return {
			"shift_types": rows,
			"server_now": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		}
	return rows


@frappe.whitelist()
def save_shift_type(
	name="",
	shift_name="",
	start_time="",
	end_time="",
	days_of_week="",
	max_employees=0,
	grace_period_minutes=0,
	early_grace_min=0,
	late_grace_min=0,
	color="",
	enabled=1,
	notes="",
):
	"""Create a new shift type or update an existing one (by `name`)."""
	_assert_manager()
	shift_name = (shift_name or "").strip()
	if not shift_name:
		frappe.throw(_("Shift name is required"))

	def _normalize_time(v):
		"""Accept 'HH:MM', 'HH:MM:SS', or a datetime/time object.
		Reject empty/garbage so MySQL doesn't choke with a cryptic 1292 error."""
		if v is None or v == "":
			return None
		s = str(v).strip()
		if not s:
			return None
		# HH:MM → HH:MM:SS
		import re
		if re.match(r"^\d{1,2}:\d{2}$", s):
			return s + ":00"
		if re.match(r"^\d{1,2}:\d{2}:\d{2}$", s):
			return s
		# Datetime-like 'YYYY-MM-DD HH:MM:SS' — pull the time half out
		if " " in s:
			tail = s.split(" ", 1)[1]
			if re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", tail):
				return tail if tail.count(":") == 2 else tail + ":00"
		return None

	start_time = _normalize_time(start_time)
	end_time   = _normalize_time(end_time)
	if not start_time or not end_time:
		frappe.throw(_("Start and End Time are required (use HH:MM format)."))

	if name:
		doc = frappe.get_doc("Pharmacy Shift Type", name)
	else:
		if frappe.db.exists("Pharmacy Shift Type", shift_name):
			frappe.throw(_(f"A shift type named '{shift_name}' already exists."))
		doc = frappe.new_doc("Pharmacy Shift Type")

	doc.shift_name            = shift_name
	doc.start_time            = start_time
	doc.end_time              = end_time
	doc.days_of_week          = days_of_week or ""
	doc.max_employees         = cint(max_employees)
	doc.grace_period_minutes  = cint(grace_period_minutes)
	doc.early_grace_min       = cint(early_grace_min)
	doc.late_grace_min        = cint(late_grace_min)
	doc.color                 = color or "#0D9488"
	doc.enabled               = cint(enabled)
	doc.notes                 = notes or ""

	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name}


@frappe.whitelist()
def delete_shift_type(name):
	"""Delete a shift type. Fails loudly if any shift references it."""
	_assert_manager()
	if frappe.db.exists("Pharmacy Shift", {"shift_type": name}):
		frappe.throw(_(
			"Can't delete this shift type — it's already referenced by at "
			"least one Pharmacy Shift. Disable it instead."
		))
	frappe.delete_doc("Pharmacy Shift Type", name, ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True}


@frappe.whitelist()
def toggle_shift_type(name):
	"""Enable / disable a shift type without deleting it."""
	_assert_manager()
	doc = frappe.get_doc("Pharmacy Shift Type", name)
	doc.enabled = 0 if doc.enabled else 1
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"name": doc.name, "enabled": cint(doc.enabled)}
