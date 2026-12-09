# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Management mode: who is the authority for orders, stock and prices.

DEFAULT = "stokzone": Stokzone is the brain (orders are processed in Stokzone, Stokzone keeps
stock and prices, Odoo is a sales channel / catalog source) - exactly the behaviour of the
base module. Nothing in this module calls Stokzone while every authority is "stokzone".

"odoo": Odoo is the ERP brain. Marketplace orders become Odoo sales orders, Odoo's free stock
and pricelist prices are published to Stokzone, deliveries and invoices are reported back.
"custom": each area is chosen on its own.

The choice is reported to Stokzone (signed `connector.settings` event) so the Stokzone side
never writes the same data back into Odoo (one writer per area).
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..client import StokzoneApi, StokzoneApiError, environment_for

_logger = logging.getLogger(__name__)

P = "erp_"  # parameter prefix inside the stokzone_connector.* namespace
AUTH = [("stokzone", "Stokzone"), ("odoo", "Odoo")]
MODES = [("stokzone", "Stokzone manages (recommended)"),
         ("odoo", "Odoo manages"),
         ("custom", "Custom (choose per area)")]
TAX_MODES = [("native", "Use the amount as it is"),
             ("tax_included", "Tax included"),
             ("tax_excluded", "Tax excluded")]
AREAS = ("orders", "stock", "price")
DEFAULT_SALE_STATUSES = "pending,processing"


class StokzoneErp(models.AbstractModel):
    _name = "stokzone.erp"
    _description = "Stokzone Connector - Odoo management mode"

    # ------------------------------------------------------------------ parameters
    @api.model
    def _c(self):
        return self.env["stokzone.connector"]

    @api.model
    def _get(self, key, default=False):
        return self._c()._get(P + key, default)

    @api.model
    def _put(self, key, value):
        return self._c()._put(P + key, value)

    @api.model
    def _flag(self, key):
        return self._c()._flag(P + key)

    @api.model
    def _int(self, key, default=0):
        try:
            return int(self._get(key) or default)
        except (TypeError, ValueError):
            return default

    @api.model
    def _record(self, model, key):
        rid = self._int(key)
        return self.env[model].browse(rid).exists() if rid else self.env[model]

    # ------------------------------------------------------------------ authority
    @api.model
    def _mode(self):
        mode = self._get("mode") or "stokzone"
        return mode if mode in dict(MODES) else "stokzone"

    @api.model
    def _authority(self, area):
        """'stokzone' or 'odoo' for orders / stock / price. Unknown values fall back to the
        safe default (Stokzone)."""
        mode = self._mode()
        if mode in ("stokzone", "odoo"):
            return mode
        value = self._get("auth_" + area) or "stokzone"
        return value if value in ("stokzone", "odoo") else "stokzone"

    @api.model
    def _odoo_manages(self, area):
        return self._authority(area) == "odoo"

    @api.model
    def _authorities(self):
        return {area: self._authority(area) for area in AREAS}

    # ------------------------------------------------------------------ API
    @api.model
    def _api(self):
        key = self._get("api_key")
        if not key:
            raise UserError(_("Enter a Stokzone Web API key (sk_live_... or sk_test_...) first."))
        if not environment_for(key):
            raise UserError(_("The Stokzone Web API key must start with sk_live_ or sk_test_."))
        return StokzoneApi(key, base_url=self._get("api_base_url") or None)

    @api.model
    def _ready(self, area):
        """True when this area is managed by Odoo, a key is configured AND this is the database
        the connection was set up in (a restored copy / staging database never writes to the
        live Stokzone account)."""
        return self._odoo_manages(area) and bool(self._get("api_key")) and self._bound_here()

    @api.model
    def _db_identity(self):
        icp = self.env["ir.config_parameter"].sudo()
        read = getattr(icp, "get_str", None) or icp.get_param  # 20.0: get_str
        uuid = read("database.uuid") or ""
        return "%s|%s" % (self.env.cr.dbname, uuid)

    @api.model
    def _bound_here(self):
        bound = self._get("bound_db")
        here = self._db_identity()
        if bound == here:
            return True
        if self._get("copy_warned") != here:
            self._put("copy_warned", here)
            self._c()._log("warning", _(
                "This database is not the one the Stokzone connection was set up in (a copy, a "
                "test database or a neutralized database). Nothing is sent to Stokzone from here. "
                "If this IS the live database now, open Settings > Stokzone and press "
                "'Use this database'."))
        return False

    @api.model
    def _bind_here(self):
        self._put("bound_db", self._db_identity())
        self._put("copy_warned", False)

    @api.model
    def _error_text(self, error):
        texts = {
            401: _("The Stokzone Web API key is not valid."),
            402: _("API access is not enabled on the Stokzone plan."),
            403: _("The Stokzone Web API key lacks the required permission (scope) or IP."),
            404: _("Not found in Stokzone."),
            409: _("Stokzone reported a conflict."),
            422: _("Stokzone did not accept the values."),
            429: _("Stokzone API quota reached; it will be retried later."),
            "network": _("Stokzone could not be reached."),
            "response": _("Stokzone returned an unexpected response."),
        }
        text = texts.get(error.code) or _("Stokzone answered HTTP %s.") % error.code
        return ("%s %s" % (text, error.detail or "")).strip()

    @api.model
    def _report_settings(self):
        """Tell Stokzone which side manages what (best effort; Stokzone also stays safe on its
        own because module-created sales orders carry the 'Stokzone /' origin)."""
        connector = self._c()
        if connector._get("state") != "connected":
            return False
        try:
            response = connector._post_event("connector.settings", {"authority": self._authorities()}, timeout=10)
            ok = bool(response is not None and response.ok)
        except Exception as exc:  # noqa: BLE001 - shown in the log, settings are saved anyway
            ok = False
            _logger.info("Stokzone Connector: settings event not delivered (%s)", type(exc).__name__)
        if not ok:
            connector._log("warning", _("Stokzone could not be told about the management mode yet; "
                                        "it will be sent again on the next save."))
        return ok


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    stokzone_erp_mode = fields.Selection(MODES, string="Management mode", default="stokzone",
                                         config_parameter="stokzone_connector.erp_mode")
    stokzone_erp_auth_orders = fields.Selection(AUTH, string="Marketplace orders are processed in",
                                                default="stokzone",
                                                config_parameter="stokzone_connector.erp_auth_orders")
    stokzone_erp_auth_stock = fields.Selection(AUTH, string="Stock is managed in", default="stokzone",
                                               config_parameter="stokzone_connector.erp_auth_stock")
    stokzone_erp_auth_price = fields.Selection(AUTH, string="Prices are managed in", default="stokzone",
                                               config_parameter="stokzone_connector.erp_auth_price")
    stokzone_erp_api_key = fields.Char(string="Stokzone Web API key",
                                       config_parameter="stokzone_connector.erp_api_key")
    stokzone_erp_environment = fields.Char(compute="_compute_stokzone_erp", string="Environment")
    stokzone_erp_is_copy = fields.Boolean(compute="_compute_stokzone_erp")
    stokzone_erp_stokzone_invoices = fields.Char(compute="_compute_stokzone_erp")
    stokzone_erp_orders_effective = fields.Boolean(compute="_compute_stokzone_erp")
    stokzone_erp_stock_effective = fields.Boolean(compute="_compute_stokzone_erp")
    stokzone_erp_price_effective = fields.Boolean(compute="_compute_stokzone_erp")
    # orders
    stokzone_erp_orders_from = fields.Datetime(string="Import orders changed after")
    stokzone_erp_store_filter = fields.Char(string="Only this Stokzone store (integration id)",
                                            config_parameter="stokzone_connector.erp_store_filter")
    stokzone_erp_sale_statuses = fields.Char(string="Stokzone statuses that create a sale",
                                             default=DEFAULT_SALE_STATUSES,
                                             config_parameter="stokzone_connector.erp_sale_statuses")
    stokzone_erp_auto_confirm = fields.Boolean(string="Confirm verified orders automatically",
                                               config_parameter="stokzone_connector.erp_auto_confirm")
    stokzone_erp_auto_cancel = fields.Boolean(string="Cancel the sale when the marketplace cancels",
                                              config_parameter="stokzone_connector.erp_auto_cancel",
                                              help="Only while nothing is delivered or invoiced.")
    stokzone_erp_import_tax_mode = fields.Selection(TAX_MODES, string="Incoming order prices",
                                                    default="tax_included",
                                                    config_parameter="stokzone_connector.erp_import_tax_mode")
    stokzone_erp_shipping_product_id = fields.Many2one("product.product", string="Shipping service product",
                                                       domain="[('type', '=', 'service')]")
    stokzone_erp_discount_product_id = fields.Many2one("product.product", string="Order discount product",
                                                       domain="[('type', '=', 'service')]")
    stokzone_erp_send_order_number = fields.Boolean(string="Write the Odoo order number to Stokzone",
                                                    config_parameter="stokzone_connector.erp_send_order_number")
    stokzone_erp_push_invoices = fields.Boolean(string="Send posted invoices (PDF) to Stokzone",
                                                config_parameter="stokzone_connector.erp_push_invoices")
    stokzone_erp_push_shipments = fields.Boolean(string="Send delivery tracking numbers to Stokzone",
                                                 config_parameter="stokzone_connector.erp_push_shipments")
    stokzone_erp_operator_id = fields.Many2one("res.users", string="Responsible for reviews",
                                               domain="[('share', '=', False)]")
    # stock / price
    stokzone_erp_stock_percent = fields.Integer(string="Publish this % of free stock", default=100,
                                                config_parameter="stokzone_connector.erp_stock_percent")
    stokzone_erp_stock_reserve = fields.Integer(string="Keep this many units back",
                                                config_parameter="stokzone_connector.erp_stock_reserve")
    stokzone_erp_pricelist_id = fields.Many2one("product.pricelist", string="Pricelist for Stokzone prices")
    stokzone_erp_export_tax_mode = fields.Selection(TAX_MODES, string="Prices sent to Stokzone",
                                                    default="tax_included",
                                                    config_parameter="stokzone_connector.erp_export_tax_mode")

    _ERP_RECORDS = (("stokzone_erp_shipping_product_id", "shipping_product_id"),
                    ("stokzone_erp_discount_product_id", "discount_product_id"),
                    ("stokzone_erp_operator_id", "operator_id"),
                    ("stokzone_erp_pricelist_id", "pricelist_id"))

    @api.depends("stokzone_erp_mode", "stokzone_erp_auth_orders", "stokzone_erp_auth_stock",
                 "stokzone_erp_auth_price", "stokzone_erp_api_key")
    def _compute_stokzone_erp(self):
        for rec in self:
            env = environment_for(rec.stokzone_erp_api_key)
            rec.stokzone_erp_environment = {"production": _("Production"), "sandbox": _("Sandbox (test)")}.get(env, "")
            erp = self.env["stokzone.erp"]
            bound = erp._get("bound_db")
            rec.stokzone_erp_is_copy = bool(bound) and bound != erp._db_identity()
            notice = erp._get("stokzone_invoices")
            rec.stokzone_erp_stokzone_invoices = notice if notice and notice != "1" else (
                _("E-invoicing is connected in Stokzone.") if notice else False)
            mode = rec.stokzone_erp_mode or "stokzone"
            for area in AREAS:
                value = mode if mode != "custom" else (rec["stokzone_erp_auth_" + area] or "stokzone")
                rec["stokzone_erp_%s_effective" % area] = value == "odoo"

    @api.model
    def get_values(self):
        res = super().get_values()
        erp = self.env["stokzone.erp"]
        for field, key in self._ERP_RECORDS:
            res[field] = erp._int(key) or False
        res["stokzone_erp_orders_from"] = erp._get("orders_from") or False
        return res

    def set_values(self):
        erp = self.env["stokzone.erp"]
        before = erp._authorities()
        key = (self.stokzone_erp_api_key or "").strip()
        if key and not environment_for(key):
            raise UserError(_("The Stokzone Web API key must start with sk_live_ or sk_test_."))
        if not (0 <= (self.stokzone_erp_stock_percent or 0) <= 100):
            raise UserError(_("The stock percentage must be between 0 and 100."))
        super().set_values()
        for field, key_name in self._ERP_RECORDS:
            erp._put(key_name, str(self[field].id) if self[field] else False)
        new_from = fields.Datetime.to_string(self.stokzone_erp_orders_from) if self.stokzone_erp_orders_from else False
        if new_from != (erp._get("orders_from") or False):
            erp._put("orders_from", new_from)
            # A new start date restarts the order cursor from that moment.
            erp._put("cursor_since", False)
            erp._put("cursor_id", False)
        after = erp._authorities()
        if "odoo" in after.values() and not erp._get("bound_db"):
            erp._bind_here()  # first set-up: this database becomes the live one
        if before != after or self.env.context.get("stokzone_force_report"):
            erp._report_settings()

    def action_stokzone_erp_test(self):
        erp = self.env["stokzone.erp"]
        self.set_values()
        try:
            erp._api().request("GET", "/products", params={"limit": 1})
        except StokzoneApiError as error:
            raise UserError(erp._error_text(error)) from None
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Stokzone", "type": "success",
                           "message": _("The Stokzone Web API key works.")}}

    def action_stokzone_erp_bind_here(self):
        """The operator confirms this database is the live one (e.g. after moving servers)."""
        self.env["stokzone.erp"]._bind_here()
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_stokzone_erp_recover(self):
        """Re-read every order changed since the start date (existing records are updated,
        never duplicated)."""
        erp = self.env["stokzone.erp"]
        self.set_values()
        erp._put("cursor_since", False)
        erp._put("cursor_id", False)
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Stokzone", "type": "info",
                           "message": _("Orders will be re-read from the start date on the next run.")}}
