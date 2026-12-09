# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Posted Odoo invoices of Stokzone orders -> Stokzone (PDF). Stokzone forwards a sales invoice
to the marketplace through its own invoice chain (Trendyol, Hepsiburada, n11, ...).

Active only when orders are processed in Odoo AND "send invoices" is enabled. The PDF is the
invoice's own attachment when there is one (e.g. the official e-invoice PDF), otherwise the
standard invoice report."""
import base64
import logging

from odoo import _, api, fields, models

from ..client import StokzoneApiError

_logger = logging.getLogger(__name__)

BATCH = 20


class AccountMove(models.Model):
    _inherit = "account.move"

    stokzone_invoice_id = fields.Char(readonly=True, copy=False, string="Stokzone invoice id")
    stokzone_invoice_error = fields.Char(readonly=True, copy=False, string="Stokzone invoice answer")

    def _stokzone_package(self):
        self.ensure_one()
        sales = self.invoice_line_ids.sale_line_ids.order_id
        if not sales and self.reversed_entry_id:
            sales = self.reversed_entry_id.invoice_line_ids.sale_line_ids.order_id
        return sales.stokzone_erp_order_id[:1]

    def _stokzone_pdf(self):
        self.ensure_one()
        attachments = self.env["ir.attachment"].search([
            ("res_model", "=", "account.move"), ("res_id", "=", self.id),
            ("mimetype", "=", "application/pdf")], order="id desc")
        main = getattr(self, "message_main_attachment_id", False)
        pdf = main if main and main.mimetype == "application/pdf" else attachments[:1]
        if pdf:
            return pdf.raw
        content, _type = self.env["ir.actions.report"]._render_qweb_pdf("account.account_invoices", self.ids)
        return content

    def _stokzone_payload(self):
        self.ensure_one()
        values = {
            "invoice_number": self.name,
            "kind": "return" if self.move_type == "out_refund" else "sale",
            "amount": round(self.amount_total, 2),
            "currency": self.currency_id.name,
            "pdf_base64": base64.b64encode(self._stokzone_pdf()).decode(),
        }
        if self.invoice_date:
            values["invoice_date"] = fields.Date.to_string(self.invoice_date) + "T00:00:00"
        if self.move_type == "out_refund":
            values["related_invoice_id"] = self.reversed_entry_id.stokzone_invoice_id or False
        return values

    @api.model
    def _cron_stokzone_invoices(self):
        erp = self.env["stokzone.erp"]
        if not (erp._ready("orders") and erp._flag("push_invoices")):
            return 0
        api_ = erp._api()
        moves = self.search([
            ("state", "=", "posted"), ("move_type", "in", ("out_invoice", "out_refund")),
            ("stokzone_invoice_id", "=", False), ("stokzone_invoice_error", "=", False),
            ("invoice_line_ids.sale_line_ids.order_id.stokzone_erp_order_id", "!=", False),
        ], order="id", limit=BATCH)
        db_key = (self.env["stokzone.connector"]._param("database.uuid") or self.env.cr.dbname)[:8]
        sent = 0
        for move in moves:
            package = move._stokzone_package()
            if not package:
                continue
            if move.move_type == "out_refund" and not move.reversed_entry_id.stokzone_invoice_id:
                move.stokzone_invoice_error = _("The original invoice was not sent to Stokzone.")
                continue
            try:
                result = api_.create_invoice(package.remote_id, move._stokzone_payload(),
                                             "odoo-inv-%s-%s" % (db_key, move.id))
            except StokzoneApiError as error:
                if error.code in (429, "network") or (isinstance(error.code, int) and error.code >= 500):
                    break  # retried by the next run
                move.stokzone_invoice_error = erp._error_text(error)[:250]
                continue
            move.write({"stokzone_invoice_id": str(result.get("id") or "sent")[:64],
                        "stokzone_invoice_error": False})
            sent += 1
        return sent

    def action_stokzone_resend_invoice(self):
        self.write({"stokzone_invoice_error": False})
        return True
