# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Posted Odoo invoices of Stokzone orders -> Stokzone (PDF). Stokzone forwards a sales invoice
to the marketplace through its own invoice chain (Trendyol, Hepsiburada, n11, ...).

Active only when orders are processed in Odoo AND "send invoices" is enabled.

Turkish e-invoice (Odoo's l10n_tr_nilvera_einvoice, Odoo 17-19): when the company is connected
to Nilvera, an invoice is sent only after Nilvera reports it as accepted ("succeed") AND the
official PDF downloaded from Nilvera is on the invoice. Odoo's own report PDF is not an official
document and is never sent for such a company. Without Nilvera the invoice's own PDF attachment is
used when there is one, otherwise the standard invoice report."""
import base64
import logging

from odoo import _, api, fields, models

from ..client import StokzoneApiError

_logger = logging.getLogger(__name__)

BATCH = 20
# Stokzone refuses an outside sales invoice when it issues the official e-invoice itself
# (e-invoice connected in Stokzone, or Stokzone already opened this order's invoice).
STOKZONE_INVOICES = ("stokzone_einvoice_active", "order_invoiced_in_stokzone")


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

    # -- Turkish e-invoice (Nilvera) --------------------------------------------------------------
    @api.model
    def _stokzone_nilvera_company_ids(self):
        """Companies whose invoices go through Odoo's Nilvera e-invoice flow."""
        company = self.env["res.company"]
        if "l10n_tr_nilvera_send_status" not in self._fields or "l10n_tr_nilvera_api_key" not in company._fields:
            return []
        return company.sudo().search([("l10n_tr_nilvera_api_key", "!=", False)]).ids

    def _stokzone_official_pdf(self):
        """The PDF Odoo downloaded from Nilvera (any PDF attachment that is not Odoo's own report)."""
        self.ensure_one()
        report = self.invoice_pdf_report_id if "invoice_pdf_report_id" in self._fields else False
        main = getattr(self, "message_main_attachment_id", False)
        if main and main.mimetype == "application/pdf" and main != report:
            return main
        attachments = self.env["ir.attachment"].search([
            ("res_model", "=", "account.move"), ("res_id", "=", self.id),
            ("mimetype", "=", "application/pdf")], order="id desc")
        return (attachments - report)[:1] if report else attachments[:1]

    def _stokzone_document_type(self):
        status = getattr(self.partner_id.commercial_partner_id, "l10n_tr_nilvera_customer_status", False)
        return {"einvoice": "e_invoice", "earchive": "e_archive"}.get(status)

    def _stokzone_pdf(self):
        self.ensure_one()
        if self.company_id.id in self._stokzone_nilvera_company_ids():
            official = self._stokzone_official_pdf()
            return official.raw if official else False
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
        document_type = self._stokzone_document_type() if self.company_id.id in             self._stokzone_nilvera_company_ids() else False
        if document_type:
            values["document_type"] = document_type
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
        domain = [
            ("state", "=", "posted"), ("move_type", "in", ("out_invoice", "out_refund")),
            ("stokzone_invoice_id", "=", False), ("stokzone_invoice_error", "=", False),
            ("invoice_line_ids.sale_line_ids.order_id.stokzone_erp_order_id", "!=", False),
        ]
        nilvera = self._stokzone_nilvera_company_ids()
        if nilvera:
            # Still being processed by Nilvera / GİB: not official yet, so not picked up (and it
            # does not take a slot of the batch either).
            domain += ["|", ("company_id", "not in", nilvera), ("l10n_tr_nilvera_send_status", "=", "succeed")]
        moves = self.search(domain, order="id", limit=BATCH)
        db_key = (self.env["stokzone.connector"]._param("database.uuid") or self.env.cr.dbname)[:8]
        sent = 0
        for move in moves:
            package = move._stokzone_package()
            if not package:
                continue
            if move.company_id.id in nilvera and not move._stokzone_official_pdf():
                if hasattr(move, "l10n_tr_nilvera_get_pdf"):  # Odoo 19: download it now
                    try:
                        with self.env.cr.savepoint():
                            move.l10n_tr_nilvera_get_pdf()
                    except Exception as error:  # noqa: BLE001 - Nilvera unreachable: next run
                        _logger.info("Stokzone: Nilvera PDF of %s not downloaded: %s", move.name, error)
                if not move._stokzone_official_pdf():
                    move.stokzone_invoice_error = _(
                        "The official e-invoice PDF is not on this invoice yet. Download it from "
                        "Nilvera (or attach it), then press Resend to Stokzone.")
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
                if error.code == 409 and getattr(error, "reason", "") == STOKZONE_INVOICES[0]:
                    # Shown in the settings; cleared as soon as Stokzone accepts an invoice again
                    # (e-invoicing disconnected in Stokzone).
                    erp._put("stokzone_invoices", (error.detail or "1")[:250])
                if error.code == 409 and getattr(error, "reason", "") in STOKZONE_INVOICES:
                    move.stokzone_invoice_error = (_(
                        "Not sent: Stokzone issues the official e-invoice of this order.") + " "
                        + (error.detail or ""))[:250]
                    continue
                move.stokzone_invoice_error = erp._error_text(error)[:250]
                continue
            move.write({"stokzone_invoice_id": str(result.get("id") or "sent")[:64],
                        "stokzone_invoice_error": False})
            if erp._get("stokzone_invoices"):
                erp._put("stokzone_invoices", False)
            sent += 1
        return sent

    def action_stokzone_resend_invoice(self):
        self.write({"stokzone_invoice_error": False})
        return True
