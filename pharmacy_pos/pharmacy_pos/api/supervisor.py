"""
Supervisor PIN management and verification.

Design per Phase 3:
  - PIN lives on User (custom field pharmacy_supervisor_pin, Password type
    — bcrypted by Frappe automatically on save).
  - Only users with one of the eligible roles can set/have a PIN and
    approve actions.
  - Self-service: any eligible user sets their own PIN.
  - Reset-only: admins (Pharmacy Owner / System Manager) can clear
    anyone's PIN but cannot view it.
  - Rate limit: 5 failed attempts within 10 minutes → user is locked for
    15 minutes. Successful verification resets the counters.
  - Every approval attempt (success and failure) is appended to the
    Pharmacy Shift's `approvals` child table.
"""

import hmac

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime, add_to_date, get_datetime
from frappe.utils.password import get_decrypted_password


def _get_stored_pin(user):
	"""Return the AES-decrypted PIN for a user, or None if not set."""
	try:
		return get_decrypted_password(
			"User", user, "pharmacy_supervisor_pin", raise_exception=False,
		)
	except Exception:
		return None


def _pin_matches(stored, provided):
	"""Constant-time equality check that tolerates None values."""
	if stored is None or provided is None:
		return False
	return hmac.compare_digest(str(stored), str(provided))


ELIGIBLE_ROLES = ("Pharmacy Manager", "Pharmacy Owner", "System Manager")

MAX_FAILS         = 5
FAIL_WINDOW_MIN   = 10
LOCKOUT_MINUTES   = 15
MIN_LEN, MAX_LEN  = 4, 6


# ──────────────────────────────────────────────────────────────────────
#  Role / eligibility helpers
# ──────────────────────────────────────────────────────────────────────


def _is_eligible(user):
	"""True iff the user has at least one supervisor-eligible role."""
	roles = set(frappe.get_roles(user))
	return bool(roles.intersection(ELIGIBLE_ROLES))


def _validate_pin_format(pin):
	pin = (pin or "").strip()
	if not pin.isdigit():
		frappe.throw(_("PIN must be numeric."))
	if not (MIN_LEN <= len(pin) <= MAX_LEN):
		frappe.throw(_(f"PIN must be {MIN_LEN}–{MAX_LEN} digits."))
	return pin


# ──────────────────────────────────────────────────────────────────────
#  Self-service PIN management
# ──────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def has_supervisor_pin(user=None):
	"""Return whether a given user (default: current) has a PIN set."""
	user = user or frappe.session.user
	if not _is_eligible(user):
		return {"eligible": False, "has_pin": False}
	return {"eligible": True, "has_pin": bool(_get_stored_pin(user))}


@frappe.whitelist()
def set_supervisor_pin(new_pin, old_pin=None):
	"""Set or change the current user's PIN. Requires old PIN if one exists."""
	user = frappe.session.user
	if not _is_eligible(user):
		frappe.throw(_("Your role is not eligible to hold a supervisor PIN."))

	new_pin = _validate_pin_format(new_pin)

	current = _get_stored_pin(user)

	if current:
		if not old_pin:
			frappe.throw(_("Enter your current PIN to change it."))
		if not _pin_matches(current, old_pin):
			frappe.throw(_("Current PIN is incorrect."))

	# Save via frappe.db.set_value with password helper; use doc.save to get
	# password-field encryption.
	doc = frappe.get_doc("User", user)
	doc.pharmacy_supervisor_pin  = new_pin
	doc.pharmacy_pin_locked_until = None
	doc.pharmacy_pin_fail_count   = 0
	doc.pharmacy_pin_first_fail_time = None
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"ok": True}


@frappe.whitelist()
def reset_supervisor_pin(user):
	"""Admin-reset someone else's PIN. Clears the hash — that user must
	set a fresh PIN on their next approval attempt.
	"""
	if user == frappe.session.user:
		# Self-reset without old PIN not allowed via this path — use
		# set_supervisor_pin with old PIN or have an admin do it.
		frappe.throw(_("Use set_supervisor_pin to change your own PIN."))

	caller_roles = set(frappe.get_roles(frappe.session.user))
	if not caller_roles.intersection(("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner or System Manager can reset PINs."), frappe.PermissionError)

	if not frappe.db.exists("User", user):
		frappe.throw(_("User not found."))
	if not _is_eligible(user):
		frappe.throw(_("Target user is not eligible to hold a supervisor PIN."))

	doc = frappe.get_doc("User", user)
	doc.pharmacy_supervisor_pin       = None
	doc.pharmacy_pin_locked_until     = None
	doc.pharmacy_pin_fail_count       = 0
	doc.pharmacy_pin_first_fail_time  = None
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"ok": True}


# ──────────────────────────────────────────────────────────────────────
#  Verification (called from close/no-sale/drop/pickup flows)
# ──────────────────────────────────────────────────────────────────────


def _log_attempt(shift_name, action, approver, result, context_amount=0, related_tx=None, notes=""):
	"""Append to Pharmacy Shift.approvals if a shift is provided."""
	if not shift_name:
		return
	try:
		shift = frappe.get_doc("Pharmacy Shift", shift_name)
		shift.append("approvals", {
			"action":              action,
			"approver":            approver,
			"approved_at":         now_datetime(),
			"result":              result,
			"context_amount":      flt(context_amount),
			"related_transaction": related_tx or "",
			"notes":               notes or "",
		})
		shift.flags.ignore_permissions = True
		shift.save()
	except Exception as exc:
		frappe.log_error(title="Supervisor approval log failed", message=str(exc))


def _is_locked(user_doc):
	"""Return True if the user is currently inside a lockout window."""
	until = getattr(user_doc, "pharmacy_pin_locked_until", None)
	if not until:
		return False
	return get_datetime(until) > now_datetime()


def _record_failure(user_doc):
	"""Count the failure; lock the user if we exceed the budget."""
	now = now_datetime()
	first = getattr(user_doc, "pharmacy_pin_first_fail_time", None)
	count = cint(getattr(user_doc, "pharmacy_pin_fail_count", 0) or 0)

	# Reset the window if last failure was long ago
	if not first or get_datetime(first) < add_to_date(now, minutes=-FAIL_WINDOW_MIN):
		first = now
		count = 1
	else:
		count += 1

	user_doc.pharmacy_pin_first_fail_time = first
	user_doc.pharmacy_pin_fail_count      = count

	if count >= MAX_FAILS:
		user_doc.pharmacy_pin_locked_until = add_to_date(now, minutes=LOCKOUT_MINUTES)
		user_doc.pharmacy_pin_fail_count   = 0
		user_doc.pharmacy_pin_first_fail_time = None


def _record_success(user_doc):
	user_doc.pharmacy_pin_locked_until      = None
	user_doc.pharmacy_pin_fail_count        = 0
	user_doc.pharmacy_pin_first_fail_time   = None


@frappe.whitelist()
def verify_supervisor_pin(approver, pin, action="Variance Override",
                           shift=None, context_amount=0, related_transaction=None, notes=""):
	"""Verify `pin` belongs to `approver` and return their user id on success.

	Called from the close-shift flow (variance over threshold), no-sale,
	and above-threshold cash drops/pickups.

	Returns: {"approved": True, "approver": "user@example.com"}
	Raises on failure (and logs the attempt to Pharmacy Shift.approvals).
	"""
	if not approver:
		frappe.throw(_("Approver user is required."))
	if not frappe.db.exists("User", approver):
		frappe.throw(_("Approver not found."))
	if not _is_eligible(approver):
		_log_attempt(shift, action, approver, "Denied", context_amount, related_transaction,
		             "Approver's role is not eligible")
		frappe.db.commit()
		frappe.throw(_("That user cannot approve this action."))

	user_doc = frappe.get_doc("User", approver)

	if _is_locked(user_doc):
		_log_attempt(shift, action, approver, "Failed PIN", context_amount, related_transaction,
		             "User is locked out")
		frappe.db.commit()
		frappe.throw(_(
			"This supervisor is temporarily locked out due to too many failed "
			"PIN attempts. Try again in a few minutes."
		))

	pin = (pin or "").strip()
	if not pin:
		frappe.throw(_("PIN is required."))

	ok = _pin_matches(_get_stored_pin(approver), pin)

	if ok:
		_record_success(user_doc)
		user_doc.flags.ignore_permissions = True
		user_doc.save()
		_log_attempt(shift, action, approver, "Approved", context_amount, related_transaction, notes)
		frappe.db.commit()
		return {"approved": True, "approver": approver}

	_record_failure(user_doc)
	user_doc.flags.ignore_permissions = True
	user_doc.save()
	_log_attempt(shift, action, approver, "Failed PIN", context_amount, related_transaction,
	             "Invalid PIN")
	frappe.db.commit()
	frappe.throw(_("Invalid PIN."))


# ──────────────────────────────────────────────────────────────────────
#  Listing helpers for the PIN management screen
# ──────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def get_eligible_supervisors():
	"""List eligible supervisors with a flag for whether each has a PIN set.

	Used by the admin "Reset PIN" UI.
	"""
	caller_roles = set(frappe.get_roles(frappe.session.user))
	if not caller_roles.intersection(("Pharmacy Owner", "System Manager")):
		frappe.throw(_("Only Pharmacy Owner or System Manager can list supervisors."), frappe.PermissionError)

	rows = frappe.db.sql(
		"""
		SELECT DISTINCT u.name AS user, u.full_name
		FROM `tabUser` u
		INNER JOIN `tabHas Role` r ON r.parent = u.name
		WHERE r.role IN ('Pharmacy Manager', 'Pharmacy Owner', 'System Manager')
		  AND u.enabled = 1 AND u.name NOT IN ('Administrator', 'Guest')
		ORDER BY u.full_name
		""",
		as_dict=True,
	)
	for r in rows:
		r["has_pin"] = bool(_get_stored_pin(r["user"]))
		locked = frappe.db.get_value("User", r["user"], "pharmacy_pin_locked_until") or ""
		r["locked_until"] = str(locked) if locked else ""
	return rows
