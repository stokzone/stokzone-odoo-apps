# -*- coding: utf-8 -*-
from odoo import api, models


class StockQuant(models.Model):
    _inherit = "stock.quant"

    def _stokzone_notify(self):
        products = self.filtered(lambda q: q.location_id.usage == "internal").product_id
        if products:
            self.env["stokzone.connector.queue"]._enqueue(
                "stock.quant.changed", "product.product", products.ids)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._stokzone_notify()
        return records

    def write(self, vals):
        res = super().write(vals)
        if "quantity" in vals:
            self._stokzone_notify()
        return res
