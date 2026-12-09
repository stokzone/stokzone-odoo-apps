# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
from odoo.tests import tagged

from odoo.addons.stokzone_connector_erp.tests.common import StokzoneErpCase


@tagged("post_install", "-at_install", "stokzone")
class TestDeliveryFeedback(StokzoneErpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        service = cls.env["product.product"].create({"name": "Yurtiçi delivery", "type": "service"})
        cls.carrier = cls.env["delivery.carrier"].create({"name": "Yurtiçi (Odoo)", "product_id": service.id})
        cls.env["stokzone.erp.carrier"].create({"stokzone_name": "Yurtiçi Kargo", "carrier_id": cls.carrier.id})

    def _validated_picking(self, oid, tracking="YK123456"):
        self.add_stock(5)
        self.serve_orders(self.package(oid))
        self.env["stokzone.erp.order"]._import_pages()
        sale = self.env["stokzone.erp.order"].search([("remote_id", "=", oid)]).sale_order_id
        self.assertEqual(sale.state, "sale")
        self.assertEqual(sale.carrier_id, self.carrier)  # mapped from the Stokzone carrier name
        picking = sale.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            if "picked" in move._fields:
                move.picked = True
        picking.carrier_tracking_ref = tracking
        picking.button_validate()
        self.assertEqual(picking.state, "done")
        return picking

    def test_validated_delivery_sends_tracking_once(self):
        self.configure(auto_confirm="True", push_shipments="True")
        picking = self._validated_picking("d1")
        self.api.on("POST", "/orders/d1/shipments", lambda p, k: (201, {"id": "shp-1", "order_id": "d1"}))
        Picking = self.env["stock.picking"]
        self.assertEqual(Picking._cron_stokzone_shipments(), 1)
        self.assertEqual(Picking._cron_stokzone_shipments(), 0)
        body = self.api.called("POST", "/orders/d1/shipments")[0][2]
        self.assertEqual(body["package_ref"], picking.name)
        self.assertEqual(body["carrier"], "Yurtiçi Kargo")
        self.assertEqual(body["tracking_numbers"], ["YK123456"])
        self.assertEqual(body["status"], "shipped")
        self.assertNotIn("items", body)  # full delivery
        self.assertEqual(picking.stokzone_shipment_id, "shp-1")

    def test_shipments_off_by_default(self):
        self.configure(auto_confirm="True")
        self._validated_picking("d2")
        self.assertEqual(self.env["stock.picking"]._cron_stokzone_shipments(), 0)
        self.assertFalse(self.api.called("POST", "/orders/d2/shipments"))

    def test_rejected_shipment_is_kept_with_reason(self):
        self.configure(auto_confirm="True", push_shipments="True")
        picking = self._validated_picking("d3")
        self.api.on("POST", "/orders/d3/shipments", lambda p, k: (422, {"detail": "bad tracking"}))
        self.assertEqual(self.env["stock.picking"]._cron_stokzone_shipments(), 0)
        self.assertIn("bad tracking", picking.stokzone_shipment_error)
