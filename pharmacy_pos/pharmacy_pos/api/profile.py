import frappe
from frappe import _
from frappe.utils import cstr
from frappe.utils.password import check_password, update_password


# Fields the user is allowed to edit on their own User record.
EDITABLE_FIELDS = (
	"first_name",
	"middle_name",
	"last_name",
	"full_name",
	"mobile_no",
	"phone",
	"bio",
	"location",
	"language",
	"time_zone",
	"user_image",
)


def _require_login():
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required"), frappe.AuthenticationError)


@frappe.whitelist()
def get_profile():
	"""Return the signed-in user's own profile for the SPA Profile page."""
	_require_login()

	user_id = frappe.session.user
	u = frappe.get_doc("User", user_id)

	return {
		"user":        u.name,
		"email":       u.email or u.name,
		"first_name":  u.first_name or "",
		"middle_name": getattr(u, "middle_name", "") or "",
		"last_name":   u.last_name or "",
		"full_name":   u.full_name or "",
		"mobile_no":   u.mobile_no or "",
		"phone":       u.phone or "",
		"bio":         getattr(u, "bio", "") or "",
		"location":    getattr(u, "location", "") or "",
		"language":    u.language or "en",
		"time_zone":   u.time_zone or frappe.defaults.get_global_default("time_zone") or "Asia/Karachi",
		"user_image":  u.user_image or "",
		"roles":       [r.role for r in (u.roles or []) if r.role],
		"enabled":     bool(u.enabled),
		"creation":    cstr(u.creation) if u.creation else "",
		"last_login":  cstr(u.last_login) if getattr(u, "last_login", None) else "",
	}


@frappe.whitelist()
def update_profile(data):
	"""Update editable fields on the signed-in user's own User record."""
	_require_login()

	if isinstance(data, str):
		data = frappe.parse_json(data)
	if not isinstance(data, dict):
		frappe.throw(_("Invalid payload"))

	user_id = frappe.session.user
	u = frappe.get_doc("User", user_id)

	for field in EDITABLE_FIELDS:
		if field in data:
			value = data.get(field)
			# Normalize None → empty string for text fields
			if value is None:
				value = ""
			u.set(field, value)

	# If first/last provided but full_name isn't, derive it.
	if ("first_name" in data or "last_name" in data) and not data.get("full_name"):
		parts = [u.first_name, getattr(u, "middle_name", None), u.last_name]
		u.full_name = " ".join([p for p in parts if p]).strip() or u.full_name

	u.flags.ignore_permissions = True
	u.save(ignore_permissions=True)
	frappe.db.commit()

	return get_profile()


@frappe.whitelist()
def change_password(old_password, new_password):
	"""Change the signed-in user's password after verifying the old one."""
	_require_login()

	old_password = cstr(old_password or "")
	new_password = cstr(new_password or "")

	if not old_password or not new_password:
		frappe.throw(_("Both current and new password are required."))
	if len(new_password) < 8:
		frappe.throw(_("New password must be at least 8 characters."))
	if old_password == new_password:
		frappe.throw(_("New password must be different from the current one."))

	user_id = frappe.session.user

	try:
		check_password(user_id, old_password)
	except frappe.AuthenticationError:
		frappe.throw(_("Current password is incorrect."), frappe.AuthenticationError)

	update_password(user_id, new_password)
	frappe.db.commit()

	return {"ok": True}
