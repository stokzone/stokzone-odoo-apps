# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
{
    "name": "Stokzone Connector",
    "summary": "Marketplace, e-commerce, cargo, e-invoice and fulfillment integration for Odoo "
               "via Stokzone: Trendyol, Hepsiburada, Amazon, Shopify, Yurtici Kargo and more. "
               "One-click connection with a least-privilege API key and real-time sync.",
    "version": "17.0.1.0.0",
    "category": "Sales/Sales",
    "author": "Stokzone",
    "website": "https://stokzone.com?utm_source=odoo_apps&utm_medium=marketplace&utm_campaign=stokzone_connector",
    "license": "LGPL-3",
    "depends": ["base_setup", "sale"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/stokzone_groups.xml",
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/stokzone_log_views.xml",
        "views/res_config_settings_views.xml",
    ],
    "images": ["static/description/banner.png", "static/description/main_screenshot.png"],
    # Odoo Apps Store "Live Preview" button (apps.odoo.com; not in the framework manifest reference).
    "live_test_url": "https://stokzone.com/en/book-a-meeting?utm_source=odoo_apps&utm_medium=marketplace&utm_campaign=stokzone_connector",
    "uninstall_hook": "uninstall_hook",
    "application": False,
    "installable": True,
}
