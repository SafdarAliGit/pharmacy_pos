import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime, today, flt


class PharmacyOrder(Document):
	def before_insert(self):
		if not self.cashier:
			self.cashier = frappe.session.user
		if not self.posting_date:
			self.posting_date = today()
		if not self.posting_time:
			self.posting_time = now_datetime().strftime("%H:%M:%S")
		self._calculate_totals()

	def before_save(self):
		self._calculate_totals()

	def _calculate_totals(self):
		net = sum(flt(i.qty) * flt(i.rate) for i in (self.order_items or []))
		for i in self.order_items or []:
			i.amount = flt(i.qty) * flt(i.rate)
		self.net_total = net
		if self.is_return:
			# Return orders carry negative amounts — do not clamp to zero
			self.grand_total = net
			self.amount_paid = net
		else:
			if flt(self.discount_percent) > 0:
				self.discount_amount = flt(net * self.discount_percent / 100, 2)
			self.grand_total = max(0, net - flt(self.discount_amount))
			if flt(self.amount_paid) > 0:
				self.change_amount = max(0, flt(self.amount_paid) - self.grand_total)
