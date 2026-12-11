# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
{
    "name": "Stokzone Connector - Management mode (Odoo as ERP)",
    "summary": "Choose who manages orders, stock and prices: Stokzone (default) or Odoo. "
               "In Odoo mode marketplace orders become Odoo sales orders, Odoo stock and prices "
               "are published to Stokzone and invoices are reported back.",
    "version": "17.0.1.0.6",
    "category": "Sales/Sales",
    "author": "Stokzone",
    "website": "https://stokzone.com",
    "license": "LGPL-3",
    "depends": ["stokzone_connector", "stokzone_connector_stock", "sale_stock", "account"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/ir.model.access.csv",
        "data/erp_data.xml",
        "views/erp_views.xml",
        "views/erp_extra_views.xml",
        "views/res_config_settings_views.xml",
    ],
    "images": ["static/description/banner.png"],
    "auto_install": True,
    "installable": True,
}
