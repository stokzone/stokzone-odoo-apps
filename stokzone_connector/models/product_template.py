# -*- coding: utf-8 -*-
from odoo import models


class ProductTemplate(models.Model):
    _inherit = "product.template"

    def write(self, vals):
        res = super().write(vals)
        if "list_price" in vals and not self.env.context.get("stokzone_skip_event"):
            self.env["stokzone.connector.queue"]._enqueue(
                "product.price.changed", "product.template", self.ids)
        return res
