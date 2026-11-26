import frappe
from frappe import _
from frappe.model.document import Document


class PharmacyShiftType(Document):
	def validate(self):
		if self.start_time and self.end_time and str(self.start_time) == str(self.end_time):
			frappe.throw(_("Start Time and End Time cannot be the same."))
		if self.max_employees is not None and int(self.max_employees or 0) < 0:
			frappe.throw(_("Max Employees cannot be negative."))
		# Normalise days to uppercase comma-separated tokens
		valid = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
		if self.days_of_week:
			tokens = [t.strip().capitalize()[:3] for t in self.days_of_week.split(",") if t.strip()]
			cleaned = [t for t in tokens if t in valid]
			self.days_of_week = ",".join(cleaned)
