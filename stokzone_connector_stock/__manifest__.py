# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
{
    "name": "Stokzone Connector - Inventory",
    "summary": "Inventory bridge for Stokzone Connector: warehouse choice and stock change notifications.",
    "version": "17.0.1.0.0",
    "category": "Inventory/Inventory",
    "author": "Stokzone",
    "website": "https://stokzone.com?utm_source=odoo_apps&utm_medium=marketplace&utm_campaign=stokzone_connector_stock",
    "license": "LGPL-3",
    "depends": ["stokzone_connector", "stock"],
    "data": ["views/res_config_settings_views.xml"],
    "images": ["static/description/banner.png"],
    "auto_install": True,
    "installable": True,
}
