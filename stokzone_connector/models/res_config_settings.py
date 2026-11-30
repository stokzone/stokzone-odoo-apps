# -*- coding: utf-8 -*-
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .stokzone_connector import DEFAULT_API_URL


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    stokzone_api_url = fields.Char(
        string="Stokzone API address", default=DEFAULT_API_URL,
        config_parameter="stokzone_connector.api_url")
    stokzone_odoo_url = fields.Char(
        string="Odoo address for Stokzone",
        config_parameter="stokzone_connector.odoo_url",
        help="Public address Stokzone uses to reach this Odoo. Leave empty to use the web base URL.")
    stokzone_consent = fields.Boolean(
        string="I agree to share data with Stokzone",
        config_parameter="stokzone_connector.consent",
        help="Stokzone reads and updates sales orders, products, prices, stock and invoices of "
             "this database through a dedicated API user. Change notifications contain only "
             "record identifiers.")
    stokzone_events_enabled = fields.Boolean(
        string="Real-time notifications",
        config_parameter="stokzone_connector.events_enabled",
        help="Notify Stokzone immediately when an order is confirmed or cancelled, stock changes "
             "or a price changes. Without it Stokzone still synchronizes periodically.")

    stokzone_state = fields.Selection(
        [("disconnected", "Not connected"), ("pending", "Waiting for confirmation in Stokzone"),
         ("connected", "Connected")], compute="_compute_stokzone_status", string="Status")
    stokzone_connected_at = fields.Char(compute="_compute_stokzone_status", string="Connected on")
    stokzone_last_report = fields.Char(compute="_compute_stokzone_status", string="Last report from Stokzone")
    stokzone_last_event_ok = fields.Char(compute="_compute_stokzone_status", string="Last notification delivered")
    stokzone_last_error = fields.Char(compute="_compute_stokzone_status", string="Last error")
    stokzone_pending_count = fields.Integer(compute="_compute_stokzone_status", string="Pending notifications")
    stokzone_failed_count = fields.Integer(compute="_compute_stokzone_status", string="Failed notifications")
    stokzone_panel_url = fields.Char(compute="_compute_stokzone_status", string="Stokzone panel")
    stokzone_bot_login = fields.Char(compute="_compute_stokzone_status", string="API user")
    stokzone_vat_mode = fields.Selection(
        [("included", "Sales prices include tax"), ("excluded", "Sales prices exclude tax"),
         ("unknown", "No default sales tax")], compute="_compute_stokzone_status", string="Tax mode")
    stokzone_currency_id = fields.Many2one("res.currency", compute="_compute_stokzone_status",
                                           string="Company currency")
    stokzone_pricelist_warning = fields.Char(compute="_compute_stokzone_status", string="Pricelist")

    @api.depends("company_id")
    def _compute_stokzone_status(self):
        connector = self.env["stokzone.connector"].sudo()
        queue = self.env["stokzone.connector.queue"].sudo()
        pending = queue.search_count([("state", "=", "pending")])
        failed = queue.search_count([("state", "=", "failed")])
        bot = connector._bot()
        for rec in self:
            company = rec.company_id or self.env.company
            rec.stokzone_state = connector._get("state") or "disconnected"
            rec.stokzone_connected_at = connector._get("connected_at") or False
            last = connector._get("last_report_at")
            rec.stokzone_last_report = ("%s (%s)" % (last, connector._get("last_report_state"))) if last else False
            rec.stokzone_last_event_ok = connector._get("last_event_ok_at") or False
            err_at = connector._get("last_event_error_at")
            rec.stokzone_last_error = ("%s - %s" % (err_at, connector._get("last_event_error"))) if err_at else False
            rec.stokzone_pending_count = pending
            rec.stokzone_failed_count = failed
            rec.stokzone_panel_url = connector._get("panel_url") or "https://app.stokzone.com"
            rec.stokzone_bot_login = bot.login if bot and bot.active else False
            rec.stokzone_vat_mode = connector._vat_mode(company)
            rec.stokzone_currency_id = company.currency_id
            pricelist = self.env["product.pricelist"].sudo().search(
                [("company_id", "in", [company.id, False])], limit=1)
            if not pricelist:
                rec.stokzone_pricelist_warning = _("No pricelist: the product sales price is used.")
            elif pricelist.currency_id != company.currency_id:
                rec.stokzone_pricelist_warning = _("Default pricelist %(pl)s is in %(cur)s, company currency is %(cc)s.",
                                                   pl=pricelist.name, cur=pricelist.currency_id.name,
                                                   cc=company.currency_id.name)
            else:
                rec.stokzone_pricelist_warning = _("%(pl)s (%(cur)s) - matches the company currency.",
                                                   pl=pricelist.name, cur=pricelist.currency_id.name)

    def _stokzone_warehouse_id(self):
        """Overridden by stokzone_connector_stock when Inventory is installed."""
        return False

    def action_stokzone_connect(self):
        self.ensure_one()
        self.set_values()
        url = self.env["stokzone.connector"]._connect(self.company_id or self.env.company,
                                                      self._stokzone_warehouse_id())
        if not url:
            raise UserError(_("Stokzone did not return a connection address."))
        if not self.env["stokzone.connector"]._check_connect_url(url):
            raise UserError(_("Stokzone returned a connection address outside the Stokzone domain; "
                              "it was not opened."))
        # target=self: a new window is opened after an RPC round-trip and browsers block it as a
        # pop-up (measured on Odoo 20). Stokzone opens in the same tab; the admin returns via Back.
        return {"type": "ir.actions.act_url", "url": url, "target": "self"}

    def action_stokzone_rotate(self):
        self.ensure_one()
        self.env["stokzone.connector"]._rotate_key()
        return self._stokzone_notify(_("A new API key and signing secret were sent to Stokzone; the old key was revoked."))

    def action_stokzone_disconnect(self):
        self.ensure_one()
        if not self.env.user._is_system():
            raise UserError(_("Only administrators can disconnect Stokzone."))
        revoked = self.env["stokzone.connector"]._disconnect(notify=True, reason="manual")
        return self._stokzone_notify(_("Disconnected. %s API key(s) revoked.") % revoked, reload=True)

    def action_stokzone_test(self):
        self.ensure_one()
        if not self.env.user._is_system():
            raise UserError(_("Only administrators can send a test notification."))
        connector = self.env["stokzone.connector"].sudo()
        if connector._get("state") != "connected":
            raise UserError(_("Connect to Stokzone first."))
        try:
            response = connector._post_event("connector.ping", {"res_model": "res.company",
                                                                "res_id": self.company_id.id})
        except requests.RequestException as exc:
            raise UserError(_("Stokzone could not be reached: %s") % type(exc).__name__) from None
        if not response.ok:
            raise UserError(_("Stokzone answered: %s") % connector._error_detail(response))
        connector._put("last_event_ok_at", fields.Datetime.to_string(fields.Datetime.now()))
        return self._stokzone_notify(_("Test notification delivered to Stokzone."))

    def _stokzone_notify(self, message, reload=False):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"message": message, "type": "success", "sticky": False,
                       "next": {"type": "ir.actions.client", "tag": "reload"} if reload else False},
        }
