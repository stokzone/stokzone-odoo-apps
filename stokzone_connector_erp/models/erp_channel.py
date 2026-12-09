# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

TRI = [("default", "Use the general setting"), ("yes", "Yes"), ("no", "No")]


class StokzoneErpChannel(models.Model):
    """Per marketplace (and optionally per Stokzone store) routing of incoming orders."""
    _name = "stokzone.erp.channel"
    _description = "Stokzone channel profile"
    _order = "platform, integration_id, id"
    _rec_name = "platform"

    active = fields.Boolean(default=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    platform = fields.Char(required=True, string="Marketplace code",
                           help="Stokzone platform code, e.g. trendyol, hepsiburada, n11, amazon.")
    integration_id = fields.Char(string="Stokzone store id",
                                 help="Optional: only orders of this Stokzone store connection.")
    warehouse_id = fields.Many2one("stock.warehouse", string="Warehouse",
                                   domain="[('company_id', '=', company_id)]")
    pricelist_id = fields.Many2one("product.pricelist", string="Pricelist")
    team_id = fields.Many2one("crm.team", string="Sales team")
    journal_id = fields.Many2one("account.journal", string="Sales journal", domain="[('type', '=', 'sale')]")
    analytic_account_id = fields.Many2one("account.analytic.account", string="Analytic account")
    auto_confirm = fields.Selection(TRI, default="default", required=True, string="Confirm automatically")
    auto_cancel = fields.Selection(TRI, default="default", required=True, string="Cancel on marketplace cancel")

    @api.constrains("platform", "integration_id", "company_id", "active")
    def _check_unique(self):
        for rec in self:
            if not (rec.platform or "").strip():
                raise ValidationError(_("The marketplace code is required."))
            same = self.search_count([
                ("id", "!=", rec.id), ("company_id", "=", rec.company_id.id),
                ("platform", "=ilike", rec.platform.strip()),
                ("integration_id", "=", rec.integration_id or False)])
            if same:
                raise ValidationError(_("A profile for this marketplace and store already exists."))

    @api.model
    def _for(self, platform, integration_id, company):
        base = [("company_id", "=", company.id), ("platform", "=ilike", (platform or "").strip())]
        if integration_id:
            exact = self.search(base + [("integration_id", "=", integration_id)], limit=1)
            if exact:
                return exact
        return self.search(base + [("integration_id", "=", False)], limit=1)

    def _decide(self, field, general):
        """Profile value when set, otherwise the general setting. Works on an empty recordset."""
        if not self:
            return general
        value = self[:1][field]
        return general if value == "default" else value == "yes"
