# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Fake Stokzone Web API + shared fixtures. No test ever reaches the network: every HTTP call
goes through FakeStokzone and is recorded."""
import json
from contextlib import contextmanager
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {}
        self.ok = status < 400

    def json(self):
        return json.loads(json.dumps(self._body))


class FakeStokzone:
    """Routes: list of (method, path_prefix, callable(path, kwargs) -> (status, body))."""

    def __init__(self):
        self.calls = []
        self.routes = []

    def on(self, method, prefix, handler):
        self.routes.insert(0, (method, prefix, handler))

    def __call__(self, method, url, headers=None, **kwargs):
        path = url.split("/web-api/v1", 1)[1]
        self.calls.append((method, path, kwargs.get("json"), kwargs.get("params"), headers or {}))
        for m, prefix, handler in self.routes:
            if m == method and path.startswith(prefix):
                status, body = handler(path, kwargs)
                return FakeResponse(status, body)
        return FakeResponse(404, {"detail": "not routed in test"})

    def called(self, method, prefix):
        return [c for c in self.calls if c[0] == method and c[1].startswith(prefix)]


class StokzoneErpCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.erp = cls.env["stokzone.erp"]
        cls.currency = cls.env.ref("base.TRY")
        cls.currency.active = True
        cls.pricelist = cls.env["product.pricelist"].create({"name": "TRY test", "currency_id": cls.currency.id})
        cls.tax = cls.env["account.tax"].create({
            "name": "KDV 20 test", "amount": 20.0, "amount_type": "percent", "type_tax_use": "sale",
            "company_id": cls.env.company.id})
        vals = {"name": "Test shirt", "default_code": "SZ-SHIRT-1", "barcode": "8690000000017",
                "list_price": 100.0, "taxes_id": [(6, 0, cls.tax.ids)], "sale_ok": True}
        if "is_storable" in cls.env["product.product"]._fields:
            vals.update(type="consu", is_storable=True)
        else:
            vals.update(type="product")
        cls.product = cls.env["product.product"].create(vals)
        cls.shipping = cls.env["product.product"].create({"name": "Shipping", "type": "service",
                                                          "list_price": 0.0, "taxes_id": [(6, 0, [])]})
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)

    def setUp(self):
        super().setUp()
        self.api = FakeStokzone()
        patcher = patch("odoo.addons.stokzone_connector_erp.client.requests.request", self.api)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------ helpers
    def configure(self, mode="odoo", **extra):
        put = self.erp._put
        put("mode", mode)
        put("api_key", "sk_test_unit")
        put("bound_db", self.erp._db_identity())
        put("orders_from", "2026-12-01 00:00:00")
        put("pricelist_id", str(self.pricelist.id))
        put("shipping_product_id", str(self.shipping.id))
        put("import_tax_mode", "tax_included")
        put("export_tax_mode", "tax_included")
        put("cursor_since", False)
        put("cursor_id", False)
        for key, value in extra.items():
            put(key, value)

    def package(self, oid="ord-1", status="pending", sku="SZ-SHIRT-1", qty=1, unit=120.0, shipping=0.0):
        item = {"id": oid + "-l1", "product_name": "Test shirt", "sku": sku, "barcode": None,
                "quantity": qty, "unit_price": unit, "line_total": unit * qty, "tax_rate": 20}
        base = {"id": oid, "platform": "trendyol", "platform_order_id": "TY-" + oid,
                "shipment_package_id": "PKG-" + oid, "integration_id": "int-1", "store_name": "Test store",
                "status": status, "currency": "TRY", "total_amount": unit * qty + shipping,
                "customer_name": "Ayşe Yılmaz", "customer_email": "ayse.%s@example.com" % oid,
                "order_date": "2026-12-09T10:00:00", "updated_at": "2026-12-09T10:00:00",
                "items": [item]}
        detail = dict(base, shipping_cost=shipping, discount_amount=0, tax_amount=0,
                      customer_phone="05550000000", shipping_method="Yurtiçi Kargo",
                      shipping_address={"full_name": "Ayşe Yılmaz", "address": "Test Sok. 1",
                                        "district": "Kadıköy", "city": "İstanbul", "postal_code": "34000",
                                        "country_code": "TR", "phone": "05550000000"})
        return base, detail

    def serve_orders(self, *packages):
        details = {d["id"]: d for _b, d in packages}
        items = [b for b, _d in packages]
        def orders(path, kwargs):
            if path == "/orders":
                return 200, {"items": items, "total": len(items), "page": 1, "page_size": 50,
                             "next_since": "2026-12-09T10:00:00+00:00",
                             "next_since_id": items[-1]["id"] if items else None, "has_more": False}
            return 200, details[path.split("/")[2]]

        self.api.on("GET", "/orders", orders)
        self.api.on("PATCH", "/orders/", lambda p, k: (200, {"id": p.split("/")[2],
                                                             "external_order_number": k["json"]["external_order_number"]}))

    def add_stock(self, qty):
        self.env["stock.quant"]._update_available_quantity(self.product, self.warehouse.lot_stock_id, qty)

    @contextmanager
    def connected(self):
        connector = self.env["stokzone.connector"]
        connector._put("state", "connected")
        sent = []

        def fake_post(this, event, data, **kw):
            sent.append((event, data))
            return FakeResponse(200, {"ok": True})

        with patch.object(type(connector), "_post_event", fake_post):
            yield sent


def now():
    return fields.Datetime.now()
