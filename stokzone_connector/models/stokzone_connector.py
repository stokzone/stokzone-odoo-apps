# -*- coding: utf-8 -*-
"""Stokzone Connector service layer.

The module is intentionally thin: business logic (order import, stock/price sync, invoicing)
lives in Stokzone and uses Odoo's standard external API. This module only:
  * creates a dedicated least-privilege bot user and an API key for it,
  * hands the key to Stokzone through a server-to-server handshake (the browser only ever
    carries a short-lived one-time code),
  * sends signed (HMAC-SHA256) change notifications so Stokzone can sync immediately,
  * shows the connection status, and revokes everything on disconnect/uninstall.
"""
import hashlib
import hmac
import inspect
import json
import logging
import secrets
import time
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)

PARAM = "stokzone_connector."
DEFAULT_API_URL = "https://api.stokzone.com"
BOT_LOGIN_PREFIX = "stokzone-connector-"
KEY_NAME = "Stokzone Connector"
HTTP_TIMEOUT = 20

# Least privilege measured against what Stokzone does through the API:
# read/confirm/cancel all sales orders, validate deliveries, write stock in inventory mode,
# write product prices (incl. variant extra prices) and read/post invoices.
# Product writes (list_price, is_storable, qty_available) come from this module's OWN narrow
# group (read + write on product.template/product.product, no create, no delete) instead of
# the broad "Product Creation" (18+) / "Sales Administrator" (17) groups - see
# security/stokzone_groups.xml and the access CSV.
BOT_GROUPS = (
    "base.group_user",
    "sales_team.group_sale_salesman_all_leads",
    "stock.group_stock_user",
    "account.group_account_invoice",
    "stokzone_connector.group_stokzone_product_writer",
)
# Older builds of this module granted these broad groups to the bot: removed on (re)connect.
LEGACY_BROAD_GROUPS = ("product.group_product_manager", "sales_team.group_sale_manager")
# The official External API documentation: "it is not possible to create keys that last for
# more than three months" (odoo.com/documentation/19.0/developer/reference/external_api.html,
# read 2026-11-30). Keys get a 90-day expiry where Odoo supports it (18.0+) and are rotated
# automatically after KEY_ROTATE_AFTER_DAYS (17.0 included, where keys cannot expire).
KEY_LIFETIME_DAYS = 90
KEY_ROTATE_AFTER_DAYS = 60


class StokzoneConnector(models.AbstractModel):
    _name = "stokzone.connector"
    _description = "Stokzone Connector"

    # ------------------------------------------------------------------ parameters
    # ir.config_parameter API: get_param/set_param up to 19.0, get_str/set_str from 20.0.
    @api.model
    def _param(self, full_key, default=False):
        icp = self.env["ir.config_parameter"].sudo()
        if hasattr(icp, "get_param"):
            return icp.get_param(full_key, default)
        value = icp.get_str(full_key, None)
        return value if value not in (None, "") else default

    @api.model
    def _get(self, key, default=False):
        return self._param(PARAM + key, default)

    @api.model
    def _flag(self, key):
        return str(self._get(key) or "").strip().lower() in ("1", "true", "yes")

    @api.model
    def _put(self, key, value):
        icp = self.env["ir.config_parameter"].sudo()
        empty = value in (None, "", False)
        if hasattr(icp, "set_param"):
            icp.set_param(PARAM + key, False if empty else value)  # False deletes the parameter
        else:
            icp.set_str(PARAM + key, None if empty else value)

    @api.model
    def _api_url(self):
        """Only HTTPS: the API key and the webhook secret travel to this address. The value can
        be changed only by an administrator (system parameter / Settings)."""
        url = (self._get("api_url") or DEFAULT_API_URL).strip().rstrip("/")
        if not url.lower().startswith("https://"):
            raise UserError(_("The Stokzone API address must start with https://"))
        return url

    @api.model
    def _odoo_url(self):
        url = self._get("odoo_url") or self._param("web.base.url")
        return (url or "").strip().rstrip("/")

    @api.model
    def _module_version(self):
        mod = self.env["ir.module.module"].sudo().search([("name", "=", "stokzone_connector")], limit=1)
        return mod.latest_version or mod.installed_version or ""

    @api.model
    def _odoo_version(self):
        try:
            from odoo.release import version
            return version
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ bot user
    @api.model
    def _groups_field(self):
        users = self.env["res.users"]
        return "group_ids" if "group_ids" in users._fields else "groups_id"

    @api.model
    def _bot_group_ids(self):
        ids = []
        for xmlid in BOT_GROUPS:
            group = self.env.ref(xmlid, raise_if_not_found=False)
            if group:
                ids.append(group.id)
        return ids

    @api.model
    def _legacy_group_ids(self):
        ids = []
        for xmlid in LEGACY_BROAD_GROUPS:
            group = self.env.ref(xmlid, raise_if_not_found=False)
            if group:
                ids.append(group.id)
        return ids

    @api.model
    def _bot_login(self):
        """Unique per database: Stokzone identifies a connection by the API login, and one
        Stokzone workspace may connect several Odoo databases."""
        db_uuid = (self._param("database.uuid") or self.env.cr.dbname or "").replace("-", "")
        return BOT_LOGIN_PREFIX + db_uuid[:8]

    @api.model
    def _bot(self):
        user_id = int(self._get("bot_user_id") or 0)
        users = self.env["res.users"].sudo().with_context(active_test=False)
        return users.browse(user_id).exists() if user_id else users.browse()

    @api.model
    def _ensure_bot(self, company):
        """Dedicated internal user without password (API-key only), as recommended by the
        Odoo External API documentation ("create and use dedicated bot users")."""
        users = self.env["res.users"].sudo().with_context(active_test=False, no_reset_password=True)
        gfield = self._groups_field()
        group_ids = self._bot_group_ids()
        login = self._bot_login()
        bot = self._bot() or users.search([("login", "=", login)], limit=1)
        if not bot:
            bot = users.create({
                "name": "Stokzone Connector (bot)",
                "login": login,
                "company_id": company.id,
                "company_ids": [(6, 0, [company.id])],
                gfield: [(6, 0, group_ids)],
            })
        else:
            vals = {}
            if bot.login != login and bot.login.startswith(BOT_LOGIN_PREFIX):
                vals["login"] = login  # older builds used one fixed login for every database
            bot.write(dict(vals, **{
                "active": True,
                "company_ids": [(4, company.id)],
                gfield: [(4, gid) for gid in group_ids]
                + [(3, gid) for gid in self._legacy_group_ids() if gid not in group_ids],
            }))
            if bot.company_id != company:
                bot.company_id = company
        self._put("bot_user_id", str(bot.id))
        return bot

    # ------------------------------------------------------------------ API keys
    @api.model
    def _generate_key(self, user):
        keys = self.env["res.users.apikeys"].with_user(user).sudo()
        name = "%s %s" % (KEY_NAME, fields.Datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        params = inspect.signature(type(keys)._generate).parameters
        if "expiration_date" in params:
            # 18.0+: always an expiry (documented maximum: three months). The cron rotates the
            # key well before it, see _cron_rotate_key.
            key = keys._generate("rpc", name, fields.Datetime.now() + timedelta(days=KEY_LIFETIME_DAYS))
        else:
            key = keys._generate("rpc", name)  # 17.0: no expiry support -> rotated by the cron
        self._put("key_created_at", fields.Datetime.to_string(fields.Datetime.now()))
        rec = self.env["res.users.apikeys"].sudo().search(
            [("user_id", "=", user.id), ("name", "=", name)], order="id desc", limit=1)
        return key, rec.id

    @api.model
    def _revoke_keys(self, user, keep_ids=()):
        if not user:
            return 0
        keys = self.env["res.users.apikeys"].sudo().search([
            ("user_id", "=", user.id), ("name", "=like", KEY_NAME + "%"),
            ("id", "not in", [k for k in keep_ids if k])])
        count = len(keys)
        if keys:
            if hasattr(keys, "_remove"):
                keys._remove()
            else:
                keys.unlink()
        return count

    # ------------------------------------------------------------------ signing / HTTP
    @api.model
    def _headers(self, body, secret, token):
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "User-Agent": "StokzoneConnector/%s (Odoo %s)" % (self._module_version(), self._odoo_version()),
            "X-Stokzone-Token": token,
            "X-Stokzone-Timestamp": ts,
            "X-Stokzone-Signature": "sha256=" + sig,
        }

    @api.model
    def _post_event(self, event, data, event_id=None, token=None, secret=None, timeout=HTTP_TIMEOUT):
        token = token or self._get("webhook_token")
        secret = secret or self._get("webhook_secret")
        if not token or not secret:
            raise UserError(_("Stokzone is not connected yet."))
        body = json.dumps({
            "event": event,
            "id": event_id or uuid.uuid4().hex,
            "occurred_at": fields.Datetime.to_string(fields.Datetime.now()),
            "data": data or {},
        }, separators=(",", ":"), default=str).encode()
        # The token travels in a header, never in the URL (keeps it out of access logs).
        url = "%s/api/v1/webhooks/odoo-connector" % self._api_url()
        # allow_redirects=False: a redirect must never carry the signed body (or a new API key
        # during rotation) to another host.
        return requests.post(url, data=body, headers=self._headers(body, secret, token),
                             timeout=timeout, allow_redirects=False)

    @api.model
    def _error_detail(self, response):
        try:
            detail = response.json().get("detail")
        except Exception:  # noqa: BLE001
            detail = None
        if isinstance(detail, list):
            detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
        return "%s (HTTP %s)" % (detail or response.reason or "", response.status_code)

    # ------------------------------------------------------------------ connect
    @api.model
    def _connect(self, company, warehouse_id=False):
        """Create/rotate the bot key and register it with Stokzone. Returns the URL the
        administrator opens to finish the connection inside Stokzone."""
        if not self.env.user._is_system():
            raise AccessError(_("Only administrators can connect Stokzone."))
        if not self._flag("consent"):
            raise UserError(_("Please confirm the data sharing consent before connecting."))
        odoo_url = self._odoo_url()
        if not odoo_url:
            raise UserError(_("Set the Odoo address Stokzone should use."))
        bot = self._ensure_bot(company)
        previous_pending = int(self._get("pending_key_id") or 0)
        key, key_id = self._generate_key(bot)
        token = secrets.token_urlsafe(32)
        secret = secrets.token_urlsafe(48)
        # Stokzone verifies the key by calling this Odoo back during the handshake: the bot
        # user and the key must be COMMITTED first, or the verification cannot see them.
        self.env.cr.commit()  # pylint: disable=invalid-commit
        payload = {
            "odoo_url": odoo_url,
            "db": self.env.cr.dbname,
            "login": bot.login,
            "api_key": key,
            "webhook_token": token,
            "webhook_secret": secret,
            "odoo_version": self._odoo_version(),
            "module_version": self._module_version(),
            "company_name": company.name,
            "warehouse_id": warehouse_id or None,
            "lang": (self.env.user.lang or "en_US")[:5],
        }
        try:
            response = requests.post("%s/api/v1/odoo-connector/handshake" % self._api_url(),
                                     json=payload, timeout=HTTP_TIMEOUT, allow_redirects=False,
                                     headers={"User-Agent": "StokzoneConnector/%s" % self._module_version()})
        except requests.RequestException as exc:
            self._log("error", _("Stokzone could not be reached: %s") % type(exc).__name__)
            self._revoke_new_key(bot, key_id)
            raise UserError(_("Stokzone could not be reached. Check the Stokzone API address "
                              "and your server's internet access.")) from None
        if response.status_code == 404:
            self._revoke_new_key(bot, key_id)
            raise UserError(_("Stokzone has not enabled module connections for this address yet."))
        if not response.ok:
            detail = self._error_detail(response)
            self._log("error", _("Handshake refused: %s") % detail)
            self._revoke_new_key(bot, key_id)
            raise UserError(_("Stokzone refused the connection: %s") % detail)
        result = response.json()
        # A previous, never-claimed key is no longer needed.
        if previous_pending and previous_pending != int(self._get("active_key_id") or 0):
            self.env["res.users.apikeys"].sudo().browse(previous_pending).exists().unlink()
        self._put("pending_key_id", str(key_id))
        self._put("pending_token", token)
        self._put("pending_secret", secret)
        self._put("company_id", str(company.id))
        if not self._get("state") or self._get("state") == "disconnected":
            self._put("state", "pending")
        self._log("info", _("Handshake accepted. Finish the connection in Stokzone (code valid for %s minutes).")
                  % int((result.get("expires_in") or 600) / 60))
        return result.get("connect_url")

    @api.model
    def _revoke_new_key(self, bot, key_id):
        """The new key was already committed (see _connect): revoke it and commit, because
        the UserError raised right after rolls the current transaction back."""
        self.env["res.users.apikeys"].sudo().browse(key_id).exists().unlink()
        self.env.cr.commit()  # pylint: disable=invalid-commit

    @api.model
    def _confirm_connected(self, data):
        """Called (through stokzone.connector.log.stokzone_report) when Stokzone claimed the
        code: the pending key/token/secret become active, every older key is revoked."""
        pending = int(self._get("pending_key_id") or 0)
        if pending:
            self._put("active_key_id", str(pending))
            self._put("webhook_token", self._get("pending_token"))
            self._put("webhook_secret", self._get("pending_secret"))
            for k in ("pending_key_id", "pending_token", "pending_secret"):
                self._put(k, False)
            self._revoke_keys(self._bot(), keep_ids=[pending])
        self._put("state", "connected")
        self._put("connected_at", fields.Datetime.to_string(fields.Datetime.now()))
        if isinstance(data, dict):
            if data.get("connection_id"):
                self._put("connection_id", str(data["connection_id"])[:64])
            if data.get("panel_url") and str(data["panel_url"]).startswith("https://"):
                self._put("panel_url", str(data["panel_url"])[:300])

    # ------------------------------------------------------------------ rotate / disconnect
    @api.model
    def _rotate_key(self):
        if not self.env.user._is_system():
            raise AccessError(_("Only administrators can rotate the key."))
        return self._do_rotate()

    @api.model
    def _do_rotate(self):
        """Rotate the API key AND the webhook signing secret together. The event is signed
        with the CURRENT secret and carries the new one; Stokzone stores both only after it has
        verified the new key against this Odoo, then the old key is revoked and the new secret
        is used from the next notification on (Stokzone accepts the previous secret for a short
        grace period so notifications already on the way are not lost)."""
        if self._get("state") != "connected":
            raise UserError(_("Connect to Stokzone first."))
        bot = self._bot()
        if not bot:
            raise UserError(_("The Stokzone bot user is missing. Connect again."))
        key, key_id = self._generate_key(bot)
        new_secret = secrets.token_urlsafe(48)
        self.env.cr.commit()  # pylint: disable=invalid-commit - Stokzone tests the new key first
        try:
            response = self._post_event("connector.key_rotated",
                                        {"api_key": key, "login": bot.login, "webhook_secret": new_secret})
        except requests.RequestException as exc:
            self._revoke_new_key(bot, key_id)
            raise UserError(_("Stokzone could not be reached: %s") % type(exc).__name__) from None
        body = {}
        try:
            body = response.json() or {}
        except Exception:  # noqa: BLE001
            body = {}
        if not (response.ok and body.get("rotated")):
            self._revoke_new_key(bot, key_id)
            raise UserError(_("Stokzone did not accept the new key: %s") % self._error_detail(response))
        self._put("active_key_id", str(key_id))
        if body.get("secret_rotated"):
            self._put("webhook_secret", new_secret)
        revoked = self._revoke_keys(bot, keep_ids=[key_id])
        self._log("info", _("API key rotated; %s old key(s) revoked.") % revoked)
        return True

    @api.model
    def _cron_rotate_key(self):
        """Daily: rotate before the key expires (and on 17.0, where keys cannot expire)."""
        if self._get("state") != "connected":
            return False
        created = fields.Datetime.from_string(self._get("key_created_at") or False)
        if created and created > fields.Datetime.now() - timedelta(days=KEY_ROTATE_AFTER_DAYS):
            return False
        try:
            return self._do_rotate()
        except Exception as exc:  # noqa: BLE001 - retried by the next run, shown in the log
            self._log("error", _("Automatic key rotation failed: %s") % type(exc).__name__)
            return False

    @api.model
    def _check_connect_url(self, url):
        """The connection page must be on Stokzone: https and the same registrable domain as
        the configured Stokzone API address (api.stokzone.com -> app.stokzone.com)."""
        try:
            target = urlsplit(url or "")
            api_host = (urlsplit(self._api_url()).hostname or "").lower()
        except ValueError:
            return False
        host = (target.hostname or "").lower()
        if target.scheme != "https" or not host or target.username or target.password:
            return False
        base = ".".join(api_host.split(".")[-2:])
        return host == base or host.endswith("." + base)

    @api.model
    def _disconnect(self, notify=True, reason="manual"):
        if notify and self._get("webhook_token") and self._get("webhook_secret"):
            try:
                self._post_event("connector.disconnected", {"reason": reason}, timeout=5)
            except Exception:  # noqa: BLE001 - best effort, the key is revoked anyway
                _logger.info("Stokzone Connector: disconnect notification not delivered")
        bot = self._bot()
        revoked = self._revoke_keys(bot)
        if bot and bot.login.startswith(BOT_LOGIN_PREFIX):
            bot.sudo().write({"active": False})
        for k in ("webhook_token", "webhook_secret", "pending_token", "pending_secret",
                  "pending_key_id", "active_key_id", "connection_id", "connected_at"):
            self._put(k, False)
        self._put("state", "disconnected")
        if "stokzone.connector.log" in self.env:
            self._log("info", _("Disconnected (%s); %s API key(s) revoked.") % (reason, revoked))
        return revoked

    # ------------------------------------------------------------------ misc
    @api.model
    def _log(self, level, message):
        self.env["stokzone.connector.log"].sudo().create({"level": level, "message": message})

    @api.model
    def _vat_mode(self, company):
        tax = getattr(company, "account_sale_tax_id", False)
        if not tax:
            return "unknown"
        return "included" if tax.price_include else "excluded"

    @api.model
    def _events_enabled(self):
        return self._get("state") == "connected" and self._flag("events_enabled")
