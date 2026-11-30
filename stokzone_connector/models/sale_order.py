# -*- coding: utf-8 -*-
from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def action_confirm(self):
        res = super().action_confirm()
        self.env["stokzone.connector.queue"]._enqueue(
            "sale.order.confirmed", "sale.order", self.filtered(lambda o: o.state == "sale").ids)
        return res

    def _action_cancel(self):
        res = super()._action_cancel()
        self.env["stokzone.connector.queue"]._enqueue(
            "sale.order.cancelled", "sale.order", self.filtered(lambda o: o.state == "cancel").ids)
        return res
