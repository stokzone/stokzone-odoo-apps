# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
{
    "name": "Stokzone Connector - Management mode: deliveries",
    "summary": "Carrier mapping and delivery tracking feedback to Stokzone when Odoo processes "
               "marketplace orders.",
    "version": "17.0.1.0.0",
    "category": "Inventory/Delivery",
    "author": "Stokzone",
    "website": "https://stokzone.com",
    "license": "LGPL-3",
    "depends": ["stokzone_connector_erp", "stock_delivery"],
    "data": [
        "security/ir.model.access.csv",
        "data/erp_delivery_data.xml",
        "views/erp_delivery_views.xml",
    ],
    "images": ["static/description/banner.png"],
    "auto_install": True,
    "installable": True,
}
