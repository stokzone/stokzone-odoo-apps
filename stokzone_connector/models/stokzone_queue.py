# -*- coding: utf-8 -*-
"""Outgoing event queue with retries.

Events are written in the SAME transaction as the business change (so a rolled-back change
never notifies Stokzone) and delivered by a cron that is triggered right after commit.
Payloads contain only model names and record ids - never customer data. If delivery keeps
failing, Stokzone's periodic polling still picks the change up: events only make sync faster.
"""
import json
import logging
from datetime import timedelta

import requests

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 8
BATCH = 50
EVENTS = (
    ("sale.order.confirmed", "Sales order confirmed"),
    ("sale.order.cancelled", "Sales order cancelled"),
    ("stock.quant.changed", "Stock changed"),
    ("product.price.changed", "Product price changed"),
    ("connector.ping", "Test event"),
)


class StokzoneConnectorQueue(models.Model):
    _name = "stokzone.connector.queue"
    _description = "Stokzone Connector Event Queue"
    _order = "id"

    event = fields.Selection(EVENTS, required=True, index=True)
    res_model = fields.Char()
    res_id = fields.Integer(index=True)
    payload = fields.Text(default="{}")
    state = fields.Selection([("pending", "Pending"), ("done", "Delivered"), ("failed", "Failed")],
                             default="pending", required=True, index=True)
    attempts = fields.Integer(default=0)
    next_try = fields.Datetime(default=fields.Datetime.now, index=True)
    sent_at = fields.Datetime()
    last_error = fields.Char()

    @api.model
    def _enqueue(self, event, res_model, res_ids, extra=None):
        connector = self.env["stokzone.connector"].sudo()
        if not connector._events_enabled() or not res_ids:
            return
        bot = connector._bot()
        if bot and self.env.uid == bot.id:
            return  # the change was made by Stokzone itself: no echo back

        queue = self.sudo()
        vals = []
        for res_id in res_ids:
            # coalesce: one pending event per (event, record) is enough
            if queue.search_count([("event", "=", event), ("res_model", "=", res_model),
                                   ("res_id", "=", res_id), ("state", "=", "pending")]):
                continue
            data = {"res_model": res_model, "res_id": res_id}
            if extra:
                data.update(extra)
            vals.append({"event": event, "res_model": res_model, "res_id": res_id,
                         "payload": json.dumps(data)})
        if vals:
            queue.create(vals)
            cron = self.env.ref("stokzone_connector.ir_cron_stokzone_send", raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()

    @api.model
    def _cron_rotate_key(self):
        return self.env["stokzone.connector"].sudo()._cron_rotate_key()

    @api.model
    def _cron_send(self):
        connector = self.env["stokzone.connector"].sudo()
        if connector._get("state") != "connected":
            return
        # Row lock: a manual "retry" or a second worker never sends the same event twice.
        self.env.cr.execute(
            "SELECT id FROM stokzone_connector_queue WHERE state = 'pending' AND next_try <= %s "
            "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (fields.Datetime.now(), BATCH))
        records = self.sudo().browse([row[0] for row in self.env.cr.fetchall()])
        for rec in records:
            rec._send_one(connector)
        if len(records) == BATCH:
            self.env.ref("stokzone_connector.ir_cron_stokzone_send")._trigger()

    def _send_one(self, connector):
        self.ensure_one()
        try:
            response = connector._post_event(self.event, json.loads(self.payload or "{}"),
                                             event_id="q%s" % self.id)
            status = response.status_code
            error = None if response.ok else connector._error_detail(response)
        except (requests.RequestException, UserError) as exc:
            status, error = 0, type(exc).__name__
        if status and 200 <= status < 300:
            self.write({"state": "done", "sent_at": fields.Datetime.now(), "last_error": False,
                        "attempts": self.attempts + 1})
            connector._put("last_event_ok_at", fields.Datetime.to_string(fields.Datetime.now()))
            return
        attempts = self.attempts + 1
        # 400/401/410: the request itself is wrong (bad signature, revoked connection) -
        # retrying cannot help. Everything else (timeouts, 404 while the feature is being
        # enabled, 5xx) is retried with exponential backoff.
        final = status in (400, 401, 410) or attempts >= MAX_ATTEMPTS
        self.write({
            "attempts": attempts,
            "state": "failed" if final else "pending",
            "next_try": fields.Datetime.now() + timedelta(minutes=min(2 ** attempts, 60)),
            "last_error": (error or "")[:250],
        })
        connector._put("last_event_error", ("%s: %s" % (self.event, error or ""))[:250])
        connector._put("last_event_error_at", fields.Datetime.to_string(fields.Datetime.now()))

    def action_retry(self):
        self.sudo().write({"state": "pending", "next_try": fields.Datetime.now(), "attempts": 0})
        self.env.ref("stokzone_connector.ir_cron_stokzone_send")._trigger()

    @api.autovacuum
    def _gc_delivered(self):
        limit = fields.Datetime.subtract(fields.Datetime.now(), days=14)
        self.sudo().search([("state", "=", "done"), ("sent_at", "<", limit)]).unlink()
