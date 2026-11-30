# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    stokzone_warehouse_id = fields.Many2one(
        "stock.warehouse", string="Stokzone warehouse",
        config_parameter="stokzone_connector.warehouse_id",
        domain="[('company_id', '=', company_id)]",
        help="Stock is read and written only in this warehouse's stock location. "
             "You can change it later in Stokzone.")

    def _stokzone_warehouse_id(self):
        return self.stokzone_warehouse_id.id or False
