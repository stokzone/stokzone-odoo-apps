# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Carrier mapping and delivery feedback for "orders are processed in Odoo".

* Stokzone carrier name (e.g. "Yurtiçi Kargo") <-> Odoo delivery carrier;
* the mapped carrier is set on the sales order prepared from a Stokzone package;
* a validated outgoing delivery with a tracking reference is reported to Stokzone
  (POST /orders/{id}/shipments, package = delivery reference, quantities per order line).
"""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.stokzone_connector_erp.client import StokzoneApiError

BATCH = 50


class StokzoneErpCarrier(models.Model):
    _name = "stokzone.erp.carrier"
    _description = "Stokzone carrier mapping"
    _rec_name = "stokzone_name"

    stokzone_name = fields.Char(required=True, string="Stokzone carrier name")
    carrier_id = fields.Many2one("delivery.carrier", required=True, string="Odoo carrier", ondelete="cascade")

    @api.constrains("stokzone_name")
    def _check_name(self):
        for rec in self:
            if not rec.stokzone_name.strip():
                raise ValidationError(_("The Stokzone carrier name is required."))
            if self.search_count([("id", "!=", rec.id), ("stokzone_name", "=ilike", rec.stokzone_name.strip())]):
                raise ValidationError(_("This Stokzone carrier is already mapped."))

    @api.model
    def _odoo_carrier(self, name):
        if not name:
            return self.env["delivery.carrier"]
        return self.search([("stokzone_name", "=ilike", name.strip())], limit=1).carrier_id

    @api.model
    def _stokzone_name(self, carrier):
        if not carrier:
            return False
        return self.search([("carrier_id", "=", carrier.id)], limit=1).stokzone_name or carrier.name


class StokzoneErpOrder(models.Model):
    _inherit = "stokzone.erp.order"

    def _sale_extra_values(self, profile):
        values = super()._sale_extra_values(profile)
        carrier = self.env["stokzone.erp.carrier"]._odoo_carrier(self.shipping_method)
        if carrier:
            values["carrier_id"] = carrier.id
        return values


class StockPicking(models.Model):
    _inherit = "stock.picking"

    stokzone_shipment_id = fields.Char(readonly=True, copy=False, string="Stokzone shipment id")
    stokzone_shipment_error = fields.Char(readonly=True, copy=False, string="Stokzone shipment answer")

    def _stokzone_items(self, package):
        self.ensure_one()
        remote = {}
        for move in self.move_ids.filtered(lambda m: m.state == "done"):
            line_id = move.sale_line_id.stokzone_remote_line_id
            if line_id:
                remote[line_id] = remote.get(line_id, 0) + int(move.quantity)
        items = [{"order_item_id": k, "quantity": v} for k, v in remote.items() if v > 0]
        full = {l.remote_line_id: int(l.quantity) for l in package.line_ids}
        return None if remote == full else items

    def _stokzone_payload(self, package):
        self.ensure_one()
        refs = [r.strip() for r in (self.carrier_tracking_ref or "").replace(";", ",").split(",") if r.strip()]
        values = {
            "package_ref": self.name[:100],
            "carrier": (self.env["stokzone.erp.carrier"]._stokzone_name(self.carrier_id) or None),
            "tracking_numbers": refs[:50],
            "status": "shipped",
        }
        url = getattr(self, "carrier_tracking_url", False)
        if url and str(url).startswith("http"):
            values["tracking_url"] = str(url)[:500]
        items = self._stokzone_items(package)
        if items:
            values["items"] = items
        return values

    @api.model
    def _cron_stokzone_shipments(self):
        erp = self.env["stokzone.erp"]
        if not (erp._ready("orders") and erp._flag("push_shipments")):
            return 0
        api_ = erp._api()
        pickings = self.search([
            ("state", "=", "done"), ("picking_type_code", "=", "outgoing"),
            ("carrier_tracking_ref", "!=", False), ("stokzone_shipment_id", "=", False),
            ("stokzone_shipment_error", "=", False),
            ("sale_id.stokzone_erp_order_id", "!=", False),
        ], order="id", limit=BATCH)
        db_key = (self.env["stokzone.connector"]._param("database.uuid") or self.env.cr.dbname)[:8]
        sent = 0
        for picking in pickings:
            package = picking.sale_id.stokzone_erp_order_id
            try:
                result = api_.create_shipment(package.remote_id, picking._stokzone_payload(package),
                                              "odoo-pick-%s-%s" % (db_key, picking.id))
            except StokzoneApiError as error:
                if error.code in (429, "network") or (isinstance(error.code, int) and error.code >= 500):
                    break
                picking.stokzone_shipment_error = erp._error_text(error)[:250]
                continue
            picking.write({"stokzone_shipment_id": str(result.get("id") or "sent")[:64],
                           "stokzone_shipment_error": False})
            sent += 1
        return sent

    def action_stokzone_resend_shipment(self):
        self.write({"stokzone_shipment_error": False})
        return True
