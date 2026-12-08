"""Pharmacy Expense — submittable DocType for cash-ledger impacting pharmacy
expense and owner-drawing entries.

The accounting posting lives in ``pharmacy_pos.pharmacy_pos.api.expenses``
(``record_expense`` creates + submits this doc then creates the matched
Journal Entry). This class is intentionally thin — just data validation and
the housekeeping fields needed for audit.
"""

import frappe
from frappe import _
from frappe.model.document import Document


class PharmacyExpense(Document):
	def validate(self):
		self._guard_amount()
		self._stamp_defaults()
		self._ensure_series_matches_type()

	def _guard_amount(self):
		if (self.amount or 0) <= 0:
			frappe.throw(_("Amount must be greater than zero."))

	def _stamp_defaults(self):
		if not self.posted_by:
			self.posted_by = frappe.session.user
		if not self.posted_date:
			from frappe.utils import today
			self.posted_date = today()
		if not self.status:
			self.status = "Pending"

	def _ensure_series_matches_type(self):
		"""Pick the right naming series for the type so the doc name
		communicates intent at a glance (PH-EXP-… vs PH-DRAW-…)."""
		if not self.naming_series or self.is_new() is False:
			return
		if self.transaction_type == "Drawing":
			self.naming_series = "PH-DRAW-.YYYY.-.####"
		else:
			self.naming_series = "PH-EXP-.YYYY.-.####"

	def on_submit(self):
		if not self.status or self.status == "Pending":
			self.db_set("status", "Posted")

	def on_cancel(self):
		self.db_set("status", "Cancelled")
