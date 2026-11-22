import frappe
from frappe.model.document import Document
from frappe.utils import cint


class PharmacySettings(Document):
	def validate(self):
		if not self.pharmacy_name:
			self.pharmacy_name = "Pharmacy POS"
		if not self.currency_symbol:
			self.currency_symbol = "₨"
		# Coerce before comparing — HTTP form posts send numeric fields as
		# strings, which breaks "<" comparisons against ints on some paths.
		ipp = cint(self.items_per_page or 0)
		if ipp and ipp < 5:
			ipp = 5
		if ipp and ipp > 200:
			ipp = 200
		self.items_per_page = ipp
