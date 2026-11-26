import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


# Standard working-hours assumptions for pay-type math.
STANDARD_MONTHLY_HOURS = 208   # 26 working days × 8 hours
STANDARD_DAILY_HOURS   = 8     # used by "Salaried + OT" overtime threshold

PAY_TYPES = ("Hourly", "Salaried", "Salaried + OT")


class PharmacyEmployee(Document):
	def validate(self):
		if self.email:
			self.email = self.email.strip().lower()
		if self.phone:
			self.phone = self.phone.strip()
		if flt(self.hourly_rate) < 0:
			frappe.throw(_("Hourly Rate cannot be negative."))
		if flt(self.salary) < 0:
			frappe.throw(_("Salary cannot be negative."))

		self.pay_type = (self.pay_type or "Hourly").strip()
		if self.pay_type not in PAY_TYPES:
			self.pay_type = "Hourly"

		# Salaried: hourly_rate is a derived cost-allocation figure, not an
		# input. Overwrite it so UI tweaks don't drift from the salary.
		if self.pay_type == "Salaried":
			if flt(self.salary) > 0:
				self.hourly_rate = round(flt(self.salary) / STANDARD_MONTHLY_HOURS, 2)
			else:
				self.hourly_rate = 0

		# Hourly: salary isn't paid, so don't let a stale number stay around
		# and mislead reports. Zero it out silently.
		if self.pay_type == "Hourly":
			self.salary = 0


def compute_labor_cost(working_hours, hourly_rate, pay_type):
	"""Single source of truth for per-shift labor cost.

	Called from both the open and close paths (and mid-shift checkout) so the
	math stays consistent wherever hours × rate is turned into money.
	"""
	hours = max(flt(working_hours), 0.0)
	rate  = flt(hourly_rate)
	ptype = (pay_type or "Hourly").strip()

	if ptype == "Salaried + OT":
		# Regular 8h/shift is covered by the flat salary; only OT hours cost
		# anything extra on this shift.
		ot_hours = max(0.0, hours - STANDARD_DAILY_HOURS)
		return round(ot_hours * rate, 2)

	# Hourly: real per-hour pay.
	# Salaried: derived rate used for cost allocation only (not actual pay).
	return round(hours * rate, 2)
