"""
Mark pre-unification Pharmacy Shifts as legacy and auto-close any that
are still Open. Runs once during migration after the new fields on
Pharmacy Shift become available.

Semantics (per Phase 1 design):
  - Every existing Pharmacy Shift without a linked POS Opening Entry is
    marked is_legacy = 1.
  - Any legacy shift still in `Open` state is force-closed at now() with
    cash_variance = 0 and a note explaining the migration. No accounting
    entries are created — these shifts were operational-only.
"""

import frappe
from frappe.utils import now_datetime


def execute():
	if not frappe.db.has_column("Pharmacy Shift", "is_legacy"):
		# DocType sync hasn't added the field yet — the migration runner
		# will come back here after the sync completes.
		return

	# ── 1. Mark legacy ────────────────────────────────────────────────
	marked = frappe.db.sql(
		"""
		UPDATE `tabPharmacy Shift`
		SET is_legacy = 1
		WHERE IFNULL(pos_opening_entry, '') = ''
		  AND IFNULL(is_legacy, 0) = 0
		"""
	)
	# `marked` is None in MariaDB; count via SELECT.
	legacy_count = frappe.db.sql(
		"SELECT COUNT(*) FROM `tabPharmacy Shift` WHERE is_legacy = 1"
	)[0][0]

	# ── 2. Auto-close any still-Open legacy shifts ────────────────────
	open_rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabPharmacy Shift`
		WHERE is_legacy = 1 AND shift_status = 'Open'
		""",
		as_dict=True,
	)

	if not open_rows:
		frappe.logger().info(
			f"[pharmacy_pos] Legacy shift migration: marked {legacy_count} row(s), "
			f"no open legacy shifts to close."
		)
		return

	closed_note = (
		f"Auto-closed during system upgrade on "
		f"{now_datetime().strftime('%Y-%m-%d %H:%M')}. "
		"Any pending reconciliation should be done manually."
	)
	now = now_datetime()
	for row in open_rows:
		doc = frappe.get_doc("Pharmacy Shift", row.name)
		doc.shift_status  = "Closed"
		doc.closing_time  = now
		doc.cash_variance = 0
		doc.actual_closing_cash = doc.expected_closing_cash or 0
		doc.closing_cash_counted = doc.actual_closing_cash
		doc.notes = ((doc.notes or "") + "\n" + closed_note).strip()
		doc.flags.ignore_permissions = True
		doc.flags.ignore_validate    = True
		doc.save()

	frappe.db.commit()
	frappe.logger().info(
		f"[pharmacy_pos] Legacy shift migration: marked {legacy_count} row(s), "
		f"force-closed {len(open_rows)} open legacy shift(s)."
	)
