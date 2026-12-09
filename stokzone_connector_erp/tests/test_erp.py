# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
import base64
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import StokzoneErpCase


@tagged("post_install", "-at_install", "stokzone")
class TestManagementMode(StokzoneErpCase):

    def test_default_is_stokzone_and_nothing_runs(self):
        """Fresh install: Stokzone is the centre, every Odoo-mode job is a no-op, no HTTP call."""
        self.erp._put("mode", False)
        self.erp._put("api_key", "sk_test_unit")
        self.assertEqual(self.erp._authorities(), {"orders": "stokzone", "stock": "stokzone", "price": "stokzone"})
        self.add_stock(5)
        self.assertFalse(self.env["stokzone.erp.order"]._cron_import())
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 0)
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_price(), 0)
        self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 0)
        self.assertEqual(self.api.calls, [])

    def test_odoo_mode_without_key_does_nothing(self):
        self.configure(api_key=False)
        self.assertFalse(self.env["stokzone.erp.order"]._cron_import())
        self.assertEqual(self.api.calls, [])

    def test_custom_mode_per_area(self):
        self.configure(mode="custom", auth_orders="stokzone", auth_stock="odoo", auth_price="stokzone")
        self.assertEqual(self.erp._authorities(), {"orders": "stokzone", "stock": "odoo", "price": "stokzone"})
        self.assertFalse(self.env["stokzone.erp.order"]._cron_import())
        self.add_stock(3)
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 1, "failed": 0, "results": [{"index": 0, "ok": True, "sku": "SZ-SHIRT-1"}]}))
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 1)
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_price(), 0)
        self.assertFalse(self.api.called("GET", "/orders"))

    def test_copied_database_never_writes(self):
        self.configure()
        self.erp._put("bound_db", "other-db|some-uuid")
        self.add_stock(4)
        self.assertFalse(self.env["stokzone.erp.order"]._cron_import())
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 0)
        self.assertEqual(self.api.calls, [])
        settings = self.env["res.config.settings"].create({})
        self.assertTrue(settings.stokzone_erp_is_copy)
        settings.action_stokzone_erp_bind_here()
        self.assertTrue(self.erp._bound_here())

    def test_unknown_mode_value_falls_back_to_stokzone(self):
        self.configure(mode="custom", auth_orders="something-else")
        self.assertEqual(self.erp._authority("orders"), "stokzone")

    def test_settings_change_is_reported_to_stokzone(self):
        with self.connected() as sent:
            settings = self.env["res.config.settings"].create({"stokzone_erp_mode": "odoo"})
            settings.set_values()
        self.assertEqual(sent[-1][0], "connector.settings")
        self.assertEqual(sent[-1][1]["authority"], {"orders": "odoo", "stock": "odoo", "price": "odoo"})

    def test_settings_reject_wrong_key(self):
        settings = self.env["res.config.settings"].create({"stokzone_erp_mode": "odoo",
                                                           "stokzone_erp_api_key": "abc"})
        with self.assertRaises(Exception):
            settings.set_values()


@tagged("post_install", "-at_install", "stokzone")
class TestOrders(StokzoneErpCase):

    def test_package_becomes_verified_confirmed_sale(self):
        self.configure(auto_confirm="True", send_order_number="True")
        self.serve_orders(self.package("o1", unit=120.0, shipping=0.0))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o1")])
        self.assertEqual(pkg.state, "sale", pkg.issue)
        sale = pkg.sale_order_id
        self.assertTrue(sale.origin.startswith("Stokzone / trendyol / "))
        self.assertEqual(sale.client_order_ref, "TY-o1")
        self.assertEqual(sale.team_id, self.env.ref("stokzone_connector_erp.crm_team_stokzone"))
        self.assertAlmostEqual(sale.amount_total, 120.0, places=2)
        self.assertAlmostEqual(sale.order_line.price_unit, 100.0, places=2)  # 120 incl. 20% -> 100
        self.assertEqual(sale.state, "sale")
        self.assertEqual(sale.partner_shipping_id.city, "İstanbul")
        self.assertEqual(sale.partner_shipping_id.parent_id, sale.partner_id)
        patches = self.api.called("PATCH", "/orders/o1")
        self.assertEqual(patches[-1][2], {"external_order_number": sale.name})
        self.assertTrue(pkg.external_number_sent)
        self.assertEqual(self.erp._get("cursor_id"), "o1")

    def test_shipping_cost_line_and_total(self):
        self.configure()
        self.serve_orders(self.package("o2", unit=120.0, shipping=29.99))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o2")])
        self.assertEqual(pkg.state, "sale", pkg.issue)
        self.assertTrue(pkg.sale_order_id.order_line.filtered(lambda l: l.stokzone_charge == "shipping"))
        self.assertEqual(pkg.sale_order_id.state, "draft")  # auto confirm is off by default

    def test_unknown_sku_goes_to_review_and_is_not_confirmed(self):
        self.configure(auto_confirm="True")
        self.serve_orders(self.package("o3", sku="NOT-IN-ODOO"))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o3")])
        self.assertEqual(pkg.state, "review")
        self.assertIn("NOT-IN-ODOO", pkg.issue)
        self.assertEqual(pkg.sale_order_id.state, "draft")

    def test_total_mismatch_goes_to_review(self):
        self.configure(auto_confirm="True")
        base, detail = self.package("o4", unit=120.0)
        base["total_amount"] = detail["total_amount"] = 150.0
        self.serve_orders((base, detail))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o4")])
        self.assertEqual(pkg.state, "review")
        self.assertEqual(pkg.sale_order_id.state, "draft")

    def test_import_twice_never_duplicates(self):
        self.configure()
        self.serve_orders(self.package("o5"))
        Order = self.env["stokzone.erp.order"]
        Order._import_pages()
        self.erp._put("cursor_since", False)
        Order._import_pages()
        self.assertEqual(Order.search_count([("remote_id", "=", "o5")]), 1)
        self.assertEqual(self.env["sale.order"].search_count([("client_order_ref", "=", "TY-o5")]), 1)

    def test_status_outside_list_is_skipped(self):
        self.configure()
        self.serve_orders(self.package("o6", status="delivered"))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o6")])
        self.assertEqual(pkg.state, "skipped")
        self.assertFalse(pkg.sale_order_id)

    def test_orders_coming_from_odoo_are_never_imported_back(self):
        self.configure()
        base, detail = self.package("o10")
        base["platform"] = detail["platform"] = "odoo"
        self.serve_orders((base, detail))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o10")])
        self.assertEqual(pkg.state, "skipped")
        self.assertFalse(pkg.sale_order_id)
        self.assertFalse(self.api.called("GET", "/orders/o10"))

    def test_review_blocks_manual_confirm_until_marked(self):
        self.configure()
        self.serve_orders(self.package("o11", sku="NOT-IN-ODOO"))
        self.env["stokzone.erp.order"]._import_pages()
        pkg = self.env["stokzone.erp.order"].search([("remote_id", "=", "o11")])
        self.assertEqual(pkg.state, "review")
        with self.assertRaises(UserError):
            pkg.sale_order_id.action_confirm()
        pkg.action_mark_reviewed()
        pkg.sale_order_id.action_confirm()
        self.assertEqual(pkg.sale_order_id.state, "sale")

    def test_failed_order_number_keeps_sale_and_is_retried(self):
        self.configure(auto_confirm="True", send_order_number="True")
        self.serve_orders(self.package("o12"))
        self.api.on("PATCH", "/orders/", lambda p, k: (503, {"detail": "down"}))
        Order = self.env["stokzone.erp.order"]
        Order._import_pages()
        pkg = Order.search([("remote_id", "=", "o12")])
        self.assertEqual(pkg.sale_order_id.state, "sale")  # not rolled back
        self.assertFalse(pkg.external_number_sent)
        self.api.on("PATCH", "/orders/", lambda p, k: (200, {"id": "o12"}))
        Order._import_pages()
        self.assertTrue(pkg.external_number_sent)

    def test_unexpected_error_does_not_block_the_cursor(self):
        self.configure()
        good_b, good_d = self.package("o14")
        bad_b, bad_d = self.package("o13")
        bad_b["items"] = bad_d["items"] = [{"id": "x", "quantity": "not-a-number", "unit_price": "?"}]
        self.serve_orders((bad_b, bad_d), (good_b, good_d))
        self.env["stokzone.erp.order"]._import_pages()
        self.assertEqual(self.erp._get("cursor_id"), "o14")
        self.assertTrue(self.env["stokzone.erp.order"].search([("remote_id", "=", "o14")]).sale_order_id)

    def test_marketplace_cancel_cancels_undelivered_sale(self):
        self.configure(auto_cancel="True")
        self.serve_orders(self.package("o7"))
        Order = self.env["stokzone.erp.order"]
        Order._import_pages()
        sale = Order.search([("remote_id", "=", "o7")]).sale_order_id
        self.assertTrue(sale)
        self.erp._put("cursor_since", False)
        self.serve_orders(self.package("o7", status="cancelled"))
        Order._import_pages()
        self.assertEqual(sale.state, "cancel")

    def test_marketplace_cancel_without_auto_cancel_needs_review(self):
        self.configure()
        self.serve_orders(self.package("o8"))
        Order = self.env["stokzone.erp.order"]
        Order._import_pages()
        self.erp._put("cursor_since", False)
        self.serve_orders(self.package("o8", status="cancelled"))
        Order._import_pages()
        pkg = Order.search([("remote_id", "=", "o8")])
        self.assertEqual(pkg.state, "review")
        self.assertNotEqual(pkg.sale_order_id.state, "cancel")

    def test_channel_profile_routes_team(self):
        self.configure()
        team = self.env["crm.team"].create({"name": "Trendyol team"})
        self.env["stokzone.erp.channel"].create({"platform": "trendyol", "team_id": team.id,
                                                 "auto_confirm": "yes"})
        self.serve_orders(self.package("o9"))
        self.env["stokzone.erp.order"]._import_pages()
        sale = self.env["stokzone.erp.order"].search([("remote_id", "=", "o9")]).sale_order_id
        self.assertEqual(sale.team_id, team)
        self.assertEqual(sale.state, "sale")  # profile overrides the general "off"

    def test_api_error_is_logged_not_raised(self):
        self.configure()
        self.api.on("GET", "/orders", lambda p, k: (401, {"detail": "bad key"}))
        self.assertEqual(self.env["stokzone.erp.order"]._import_pages(), 0)
        log = self.env["stokzone.connector.log"].search([], limit=1)
        self.assertIn("not valid", log.message)


@tagged("post_install", "-at_install", "stokzone")
class TestStockAndPrice(StokzoneErpCase):

    def test_stock_percent_reserve_and_only_changes(self):
        self.configure(stock_percent="50", stock_reserve="1")
        self.add_stock(10)
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 1, "failed": 0, "results": [{"index": 0, "ok": True, "sku": "SZ-SHIRT-1"}]}))
        Sync = self.env["stokzone.erp.sync"]
        self.assertEqual(Sync._cron_stock(), 1)
        sent = self.api.called("PATCH", "/products/variants/bulk")[-1][2]["items"]
        self.assertEqual(sent, [{"sku": "SZ-SHIRT-1", "stock": 4}])  # floor(10*50%) - 1
        self.assertEqual(self.product.stokzone_kind, "variant")
        self.erp._put("scan_stock", False)
        self.assertEqual(Sync._cron_stock(), 0)  # unchanged -> nothing sent
        self.assertEqual(len(self.api.called("PATCH", "/products/variants/bulk")), 1)

    def test_stock_only_from_the_chosen_warehouse(self):
        other = self.env["stock.warehouse"].create({"name": "Other WH", "code": "OTH"})
        self.env["stock.quant"]._update_available_quantity(self.product, other.lot_stock_id, 50)
        self.add_stock(3)
        self.configure()
        self.env["stokzone.connector"]._put("warehouse_id", str(self.warehouse.id))
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 1, "failed": 0, "results": [{"index": 0, "ok": True}]}))
        self.env["stokzone.erp.sync"]._cron_stock()
        items = self.api.called("PATCH", "/products/variants/bulk")[-1][2]["items"]
        self.assertEqual(items, [{"sku": "SZ-SHIRT-1", "stock": 3}])

    def test_simple_product_fallback_and_missing(self):
        self.configure()
        self.add_stock(7)
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 0, "failed": 1, "results": [{"index": 0, "ok": False, "error": "variant not found"}]}))
        self.api.on("PATCH", "/products/SZ-SHIRT-1/stock", lambda p, k: (200, {
            "sku": "SZ-SHIRT-1", "stock": 7, "queued_push": True}))
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 1)
        self.assertEqual(self.product.stokzone_kind, "simple")
        self.assertEqual(self.product.stokzone_last_stock, 7)

    def test_unknown_sku_is_marked_missing(self):
        self.configure()
        self.add_stock(2)
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 0, "failed": 1, "results": [{"index": 0, "ok": False}]}))
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 0)
        self.assertEqual(self.product.stokzone_kind, "missing")

    def test_price_tax_included(self):
        self.configure()
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 1, "failed": 0, "results": [{"index": 0, "ok": True}]}))
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_price(), 1)
        items = self.api.called("PATCH", "/products/variants/bulk")[-1][2]["items"]
        self.assertEqual(items, [{"sku": "SZ-SHIRT-1", "price": 120.0}])

    def test_price_tax_excluded(self):
        self.configure(export_tax_mode="tax_excluded")
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (200, {
            "updated": 1, "failed": 0, "results": [{"index": 0, "ok": True}]}))
        self.env["stokzone.erp.sync"]._cron_price()
        items = self.api.called("PATCH", "/products/variants/bulk")[-1][2]["items"]
        self.assertEqual(items, [{"sku": "SZ-SHIRT-1", "price": 100.0}])

    def test_quota_stops_the_run(self):
        self.configure()
        self.add_stock(1)
        self.api.on("PATCH", "/products/variants/bulk", lambda p, k: (429, {"detail": "slow down"}))
        self.assertEqual(self.env["stokzone.erp.sync"]._cron_stock(), 0)
        self.assertEqual(self.product.stokzone_last_stock, -1)  # retried next run


@tagged("post_install", "-at_install", "stokzone")
class TestInvoices(StokzoneErpCase):

    def test_posted_invoice_is_sent_once(self):
        journal = self.env["account.journal"].search([("type", "=", "sale"),
                                                      ("company_id", "=", self.env.company.id)], limit=1)
        if not journal:
            self.skipTest("no sales journal (no chart of accounts) in this database")
        self.configure(auto_confirm="True", push_invoices="True")
        self.serve_orders(self.package("i1"))
        self.env["stokzone.erp.order"]._import_pages()
        sale = self.env["stokzone.erp.order"].search([("remote_id", "=", "i1")]).sale_order_id
        self.assertEqual(sale.state, "sale")
        sale.order_line.qty_delivered = 1
        move = sale._create_invoices()
        move.action_post()
        self.api.on("POST", "/orders/i1/invoices", lambda p, k: (201, {"id": "inv-remote-1", "order_id": "i1"}))
        with patch.object(type(move), "_stokzone_pdf", lambda self: b"%PDF-1.4 test"):
            self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 1)
            self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 0)
        body = self.api.called("POST", "/orders/i1/invoices")[0][2]
        self.assertEqual(body["invoice_number"], move.name)
        self.assertEqual(body["kind"], "sale")
        self.assertEqual(move.stokzone_invoice_id, "inv-remote-1")
        headers = self.api.called("POST", "/orders/i1/invoices")[0][4]
        self.assertTrue(headers.get("Idempotency-Key"))

    def test_stokzone_einvoice_refusal_is_final(self):
        """E-invoice connected in Stokzone: Stokzone refuses, the invoice is marked and not retried."""
        journal = self.env["account.journal"].search([("type", "=", "sale"),
                                                      ("company_id", "=", self.env.company.id)], limit=1)
        if not journal:
            self.skipTest("no sales journal (no chart of accounts) in this database")
        self.configure(auto_confirm="True", push_invoices="True")
        self.serve_orders(self.package("i2"))
        self.env["stokzone.erp.order"]._import_pages()
        sale = self.env["stokzone.erp.order"].search([("remote_id", "=", "i2")]).sale_order_id
        sale.order_line.qty_delivered = 1
        move = sale._create_invoices()
        move.action_post()
        self.api.on("POST", "/orders/i2/invoices", lambda p, k: (409, {"detail": {
            "code": "stokzone_einvoice_active", "message": "E-fatura Stokzone'da bagli (KolayBi)."}}))
        with patch.object(type(move), "_stokzone_pdf", lambda self: b"%PDF-1.4 test"):
            self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 0)
            self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 0)
        self.assertEqual(len(self.api.called("POST", "/orders/i2/invoices")), 1)
        self.assertIn("KolayBi", move.stokzone_invoice_error)
        self.assertFalse(move.stokzone_invoice_id)
        erp = self.env["stokzone.erp"]
        self.assertIn("KolayBi", erp._get("stokzone_invoices"))
        settings = self.env["res.config.settings"].create({})
        self.assertIn("KolayBi", settings.stokzone_erp_stokzone_invoices)
        # E-invoicing disconnected in Stokzone: the next invoice is accepted, the notice goes away.
        self.api.on("POST", "/orders/i2/invoices", lambda p, k: (201, {"id": "inv-i2"}))
        move.action_stokzone_resend_invoice()
        with patch.object(type(move), "_stokzone_pdf", lambda self: b"%PDF-1.4 test"):
            self.assertEqual(self.env["account.move"]._cron_stokzone_invoices(), 1)
        self.assertFalse(erp._get("stokzone_invoices"))
        self.assertFalse(self.env["res.config.settings"].create({}).stokzone_erp_stokzone_invoices)


@tagged("post_install", "-at_install", "stokzone")
class TestNilveraInvoices(StokzoneErpCase):
    """Turkish e-invoice: only the official (Nilvera) PDF of an accepted invoice is sent."""

    def _posted_invoice(self, oid):
        if "l10n_tr_nilvera_send_status" not in self.env["account.move"]._fields:
            self.skipTest("l10n_tr_nilvera_einvoice is not installed")
        journal = self.env["account.journal"].search([("type", "=", "sale"),
                                                      ("company_id", "=", self.env.company.id)], limit=1)
        if not journal:
            self.skipTest("no sales journal (no chart of accounts) in this database")
        self.env.company.sudo().l10n_tr_nilvera_api_key = "test-key"
        self.configure(auto_confirm="True", push_invoices="True")
        self.serve_orders(self.package(oid))
        self.env["stokzone.erp.order"]._import_pages()
        sale = self.env["stokzone.erp.order"].search([("remote_id", "=", oid)]).sale_order_id
        sale.order_line.qty_delivered = 1
        move = sale._create_invoices()
        move.action_post()
        move.partner_id.commercial_partner_id.l10n_tr_nilvera_customer_status = "earchive"
        self.api.on("POST", "/orders/%s/invoices" % oid, lambda p, k: (201, {"id": "inv-n1"}))
        return move

    def test_waits_until_nilvera_accepts_and_sends_official_pdf(self):
        move = self._posted_invoice("n1")
        Move = self.env["account.move"]
        no_download = patch.object(type(move), "l10n_tr_nilvera_get_pdf", lambda self: None, create=True)
        with no_download:
            for status in ("not_sent", "sent", "waiting"):
                move.l10n_tr_nilvera_send_status = status
                self.assertEqual(Move._cron_stokzone_invoices(), 0)
                self.assertFalse(move.stokzone_invoice_error)
            # Accepted, but only Odoo's own report exists: never sent, the user is told why.
            move.l10n_tr_nilvera_send_status = "succeed"
            self.assertEqual(Move._cron_stokzone_invoices(), 0)
            self.assertTrue(move.stokzone_invoice_error)
            self.assertFalse(self.api.called("POST", "/orders/n1/invoices"))
            official = self.env["ir.attachment"].create({
                "name": "GIB2026000000001.pdf", "res_model": "account.move", "res_id": move.id,
                "raw": b"%PDF-1.4 official", "mimetype": "application/pdf", "type": "binary"})
            move.message_main_attachment_id = official
            move.action_stokzone_resend_invoice()
            self.assertEqual(Move._cron_stokzone_invoices(), 1)
        body = self.api.called("POST", "/orders/n1/invoices")[0][2]
        self.assertEqual(base64.b64decode(body["pdf_base64"]), b"%PDF-1.4 official")
        self.assertEqual(body["document_type"], "e_archive")
        self.assertEqual(move.stokzone_invoice_id, "inv-n1")
