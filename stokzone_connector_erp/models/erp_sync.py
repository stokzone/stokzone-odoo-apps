# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Odoo -> Stokzone stock and price publication ("stock / prices are managed in Odoo").

Only active for the area(s) the management mode gives to Odoo (default: Stokzone manages both,
nothing is sent). Products are matched by Internal Reference (= Stokzone SKU).

* stock = free quantity (on hand minus reservations) in the chosen warehouse, x percentage,
  minus the units kept back, rounded down, never below 0;
* price = chosen pricelist price for one unit (sales price without a pricelist), converted to
  tax included / excluded with the product's sales taxes;
* only CHANGED values are sent (last confirmed value is stored per product);
* variants go through the bulk endpoint (100 rows per request); a row Stokzone does not know as
  a variant is retried on the simple-product endpoint; the kind found is remembered.
"""
import logging
import math

from odoo import _, api, fields, models

from ..client import StokzoneApiError

_logger = logging.getLogger(__name__)

BATCH = 100
SCAN_PER_RUN = 2000
KINDS = [("unknown", "Unknown"), ("variant", "Stokzone variant"), ("simple", "Stokzone product"),
         ("missing", "Not in Stokzone")]


class ProductProduct(models.Model):
    _inherit = "product.product"

    stokzone_kind = fields.Selection(KINDS, default="unknown", copy=False, readonly=True,
                                     string="Stokzone record")
    stokzone_last_stock = fields.Integer(default=-1, copy=False, readonly=True,
                                         string="Last stock sent to Stokzone")
    stokzone_last_price = fields.Float(default=-1.0, copy=False, readonly=True, digits="Product Price",
                                       string="Last price sent to Stokzone")
    stokzone_synced_at = fields.Datetime(copy=False, readonly=True, string="Last sent to Stokzone")
    stokzone_sync_error = fields.Char(copy=False, readonly=True, string="Stokzone answer")


class StokzoneErpSync(models.AbstractModel):
    _name = "stokzone.erp.sync"
    _description = "Stokzone Connector - stock and price publication"

    @api.model
    def _storable_domain(self):
        Product = self.env["product.product"]
        if "is_storable" in Product._fields:  # 18.0+
            return [("is_storable", "=", True)]
        return [("type", "=", "product")]  # 17.0

    @api.model
    def _products(self, area):
        erp = self.env["stokzone.erp"]
        domain = [("default_code", "!=", False), ("active", "=", True)]
        if area == "stock":
            domain += self._storable_domain()
        else:
            domain += [("sale_ok", "=", True)]
        cursor = erp._int("scan_%s" % area)
        products = self.env["product.product"].search(domain + [("id", ">", cursor)], order="id",
                                                      limit=SCAN_PER_RUN)
        erp._put("scan_%s" % area, str(products[-1].id) if len(products) == SCAN_PER_RUN else False)
        return products

    @api.model
    def _warehouse(self):
        wid = self.env["stokzone.connector"]._get("warehouse_id")
        warehouse = self.env["stock.warehouse"].browse(int(wid)).exists() if wid else self.env["stock.warehouse"]
        return warehouse or self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)

    @api.model
    def _stock_values(self, products):
        erp = self.env["stokzone.erp"]
        percent = max(0, min(100, erp._int("stock_percent", 100)))
        reserve = max(0, erp._int("stock_reserve", 0))
        warehouse = self._warehouse()
        ctx = {"warehouse": warehouse.id, "warehouse_id": warehouse.id} if warehouse else {}  # 17: warehouse, 18+: warehouse_id
        values = {}
        for product in products.with_context(**ctx):
            free = max(0.0, product.free_qty)
            values[product.id] = max(0, int(math.floor(free * percent / 100.0)) - reserve)
        return values

    @api.model
    def _price_values(self, products):
        erp = self.env["stokzone.erp"]
        pricelist = erp._record("product.pricelist", "pricelist_id")
        mode = erp._get("export_tax_mode") or "tax_included"
        values = {}
        for product in products:
            price = pricelist._get_product_price(product, 1.0) if pricelist else product.lst_price
            taxes = product.taxes_id.filtered(
                lambda t: t.company_id in (self.env.company, False) or not t.company_id)
            if taxes and all(t.amount_type == "percent" for t in taxes):
                rate = sum(taxes.mapped("amount")) / 100.0
                included = all(taxes.mapped("price_include"))
                excluded = not any(taxes.mapped("price_include"))
                if mode == "tax_included" and excluded:
                    price = price * (1 + rate)
                elif mode == "tax_excluded" and included:
                    price = price / (1 + rate)
            values[product.id] = round(price, 2)
        return values

    # ------------------------------------------------------------------ crons
    @api.model
    def _cron_stock(self):
        if not self.env["stokzone.erp"]._ready("stock"):
            return 0
        products = self._products("stock")
        return self._publish("stock", products, self._stock_values(products))

    @api.model
    def _cron_price(self):
        if not self.env["stokzone.erp"]._ready("price"):
            return 0
        products = self._products("price")
        return self._publish("price", products, self._price_values(products))

    # ------------------------------------------------------------------ publish
    @api.model
    def _publish(self, field, products, values):
        erp = self.env["stokzone.erp"]
        last = "stokzone_last_stock" if field == "stock" else "stokzone_last_price"
        changed = products.filtered(lambda p: values.get(p.id) is not None
                                    and round(p[last], 2) != round(values[p.id], 2))
        if not changed:
            return 0
        api_ = erp._api()
        now = fields.Datetime.now()
        sent = 0
        simple = changed.filtered(lambda p: p.stokzone_kind == "simple")
        bulk = changed - simple
        retry_simple = self.env["product.product"]
        for start in range(0, len(bulk), BATCH):
            chunk = bulk[start:start + BATCH]
            items = [{"sku": p.default_code, field: values[p.id]} for p in chunk]
            try:
                rows = api_.bulk(items)
            except StokzoneApiError as error:
                if error.code == 429:
                    erp._c()._log("warning", erp._error_text(error))
                    return sent
                erp._c()._log("error", _("Stokzone %(field)s update failed: %(err)s") % {
                    "field": field, "err": erp._error_text(error)})
                return sent
            for index, product in enumerate(chunk):
                row = rows.get(index) or {}
                if row.get("ok"):
                    product.write({last: values[product.id], "stokzone_kind": "variant",
                                   "stokzone_synced_at": now, "stokzone_sync_error": False})
                    sent += 1
                else:
                    retry_simple |= product
        for product in simple | retry_simple:
            try:
                api_.set_product_value(product.default_code, field, values[product.id])
            except StokzoneApiError as error:
                if error.code == 429:
                    erp._c()._log("warning", erp._error_text(error))
                    return sent
                kind = "missing" if error.code == 404 else product.stokzone_kind
                # Remember the attempted value so an unknown SKU is not retried every run;
                # it is tried again as soon as the Odoo value changes.
                product.write({last: values[product.id] if error.code == 404 else product[last],
                               "stokzone_kind": kind, "stokzone_sync_error": erp._error_text(error)[:250]})
                continue
            product.write({last: values[product.id], "stokzone_kind": "simple",
                           "stokzone_synced_at": now, "stokzone_sync_error": False})
            sent += 1
        return sent

    @api.model
    def action_send_now(self):
        stock = self._cron_stock()
        price = self._cron_price()
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Stokzone", "type": "info",
                           "message": _("Sent to Stokzone: %(s)s stock and %(p)s price update(s).") % {
                               "s": stock, "p": price}}}
