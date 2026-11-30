# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import AccessError

ALLOWED_STATES = ("connected", "sync_ok", "sync_error", "disconnected")


class StokzoneConnectorLog(models.Model):
    _name = "stokzone.connector.log"
    _description = "Stokzone Connector Log"
    _order = "id desc"

    level = fields.Selection([("info", "Info"), ("warning", "Warning"), ("error", "Error")],
                             default="info", required=True)
    source = fields.Selection([("odoo", "Odoo"), ("stokzone", "Stokzone")], default="odoo",
                              required=True)
    message = fields.Char(required=True)

    @api.model
    def stokzone_report(self, state=None, message="", data=None):
        """Entry point called by Stokzone through the external API with the bot's key.

        Only the Stokzone bot user (or an administrator) may call it. It never accepts
        credentials; it only records the status shown on the settings page."""
        connector = self.env["stokzone.connector"].sudo()
        bot = connector._bot()
        if not (bot and self.env.uid == bot.id) and not self.env.user._is_system():
            raise AccessError(_("Not allowed."))
        if state not in ALLOWED_STATES:
            return False
        if state == "connected":
            connector._confirm_connected(data or {})
        elif state == "disconnected":
            connector._put("state", "disconnected")
        connector._put("last_report_at", fields.Datetime.to_string(fields.Datetime.now()))
        connector._put("last_report_state", state)
        text = (message or "").strip()[:500] or {
            "connected": _("Connected to Stokzone."),
            "sync_ok": _("Stokzone synchronization succeeded."),
            "sync_error": _("Stokzone synchronization failed."),
            "disconnected": _("Stokzone ended the connection."),
        }[state]
        self.sudo().create({"level": "error" if state == "sync_error" else "info",
                            "source": "stokzone", "message": text})
        return True

    @api.autovacuum
    def _gc_old_logs(self):
        limit = fields.Datetime.subtract(fields.Datetime.now(), days=90)
        self.sudo().search([("create_date", "<", limit)]).unlink()
