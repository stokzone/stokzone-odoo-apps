# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Marketplace orders from Stokzone -> Odoo sales orders ("orders are processed in Odoo").

Only active when the management mode lets Odoo process orders (default: Stokzone does).
Flow (cron every 10 minutes, or the "Import now" button):
  1. read changed packages with the Stokzone cursor (`since` + `since_id`, items included);
  2. store each package once (`remote_id` = Stokzone order id; a split order has one record per
     package - never grouped by the marketplace order number);
  3. a new / changed package in a sale status -> read the detail and prepare a DRAFT sales
     order: contact by e-mail/phone (new contact otherwise), delivery address, products by SKU
     then barcode, price tax conversion, shipping/discount lines, channel profile routing;
  4. the draft is compared with the source (lines, quantities, total). Any difference keeps it
     in review with the reason; only a verified draft is confirmed automatically (if enabled);
  5. a marketplace cancellation cancels the sale only while nothing is delivered or invoiced,
     otherwise the responsible person gets an activity.
The origin of every sale is "Stokzone / <platform> / <package>": Stokzone never re-imports
these orders as Odoo shop orders.
"""
import hashlib
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import email_normalize

from ..client import StokzoneApiError

_logger = logging.getLogger(__name__)

ORIGIN_PREFIX = "Stokzone / "
PAGES_PER_RUN = 4
MAX_ATTEMPTS = 5
STATES = [("new", "New"), ("sale", "Sale prepared"), ("review", "Needs review"),
          ("skipped", "Not imported"), ("cancelled", "Cancelled"), ("error", "Error")]
PLATFORM_NAMES = {"trendyol": "Trendyol", "hepsiburada": "Hepsiburada", "n11": "n11", "amazon": "Amazon",
                  "amazon_tr": "Amazon TR", "pazarama": "Pazarama", "ciceksepeti": "Çiçeksepeti",
                  "pttavm": "PttAVM", "idefix": "İdefix", "koctas": "Koçtaş", "teknosa": "Teknosa",
                  "beymen": "Beymen", "boyner": "Boyner", "flo": "FLO", "shopify": "Shopify",
                  "woocommerce": "WooCommerce", "etsy": "Etsy", "lcw": "LC Waikiki"}


def _f(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _t(value, size=255):
    return str(value).strip()[:size] if value not in (None, False) else ""


class StokzoneErpOrder(models.Model):
    _name = "stokzone.erp.order"
    _description = "Stokzone marketplace package"
    _order = "order_date desc, id desc"
    _rec_name = "order_number"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    remote_id = fields.Char(required=True, index=True, readonly=True, string="Stokzone id")
    platform = fields.Char(readonly=True, string="Marketplace")
    integration_id = fields.Char(readonly=True, string="Stokzone store id")
    store_name = fields.Char(readonly=True, string="Store")
    order_number = fields.Char(readonly=True, string="Marketplace order no")
    package_number = fields.Char(readonly=True, string="Package no")
    remote_status = fields.Char(readonly=True, string="Stokzone status")
    payment_status = fields.Char(readonly=True)
    payment_method = fields.Char(readonly=True)
    currency_code = fields.Char(readonly=True, string="Currency")
    total = fields.Float(readonly=True, digits="Product Price")
    shipping_cost = fields.Float(readonly=True, digits="Product Price")
    discount_amount = fields.Float(readonly=True, digits="Product Price")
    tax_amount = fields.Float(readonly=True, digits="Product Price")
    customer_name = fields.Char(readonly=True)
    customer_email = fields.Char(readonly=True)
    customer_phone = fields.Char(readonly=True)
    shipping_method = fields.Char(readonly=True, string="Carrier (Stokzone)")
    tracking_number = fields.Char(readonly=True)
    address_json = fields.Text(readonly=True)
    order_date = fields.Datetime(readonly=True)
    remote_updated_at = fields.Char(readonly=True)
    revision = fields.Char(readonly=True, copy=False)
    detail_loaded = fields.Boolean(readonly=True, copy=False)
    state = fields.Selection(STATES, default="new", required=True, index=True)
    issue = fields.Text(readonly=True, string="Reason")
    partner_id = fields.Many2one("res.partner", string="Odoo customer",
                                 help="Choose the contact when it could not be decided automatically.")
    sale_order_id = fields.Many2one("sale.order", readonly=True, copy=False, index=True, ondelete="set null")
    sale_state = fields.Selection(related="sale_order_id.state", string="Sale status")
    external_number_sent = fields.Boolean(readonly=True, copy=False)
    attempts = fields.Integer(readonly=True, copy=False, string="Failed attempts")
    line_ids = fields.One2many("stokzone.erp.order.line", "order_id", string="Lines")

    # ------------------------------------------------------------------ import
    @api.model
    def _cron_import(self):
        if not self.env["stokzone.erp"]._ready("orders"):
            return False
        return self._import_pages(commit=True)

    @api.model
    def _since(self):
        erp = self.env["stokzone.erp"]
        since = erp._get("cursor_since")
        if since:
            return since, erp._get("cursor_id") or None
        start = erp._get("orders_from")
        if not start:
            return None, None
        return fields.Datetime.from_string(start).strftime("%Y-%m-%dT%H:%M:%S+00:00"), None

    def init(self):
        # One package per company, one sale per package - even if two imports race.
        self.env.cr.execute("CREATE UNIQUE INDEX IF NOT EXISTS stokzone_erp_order_company_remote_uniq "
                            "ON stokzone_erp_order (company_id, remote_id)")

    @api.model
    def _import_pages(self, commit=False, pages=PAGES_PER_RUN):
        # Only one import at a time (cron and "Import now" must not read the same page twice).
        self.env.cr.execute("SELECT pg_try_advisory_lock(hashtext('stokzone_erp_order_import'))")
        if not self.env.cr.fetchone()[0]:
            return 0
        try:
            done = self._import_pages_locked(commit, pages)
            done += self._retry_failed(commit)
            return done
        finally:
            self.env.cr.execute("SELECT pg_advisory_unlock(hashtext('stokzone_erp_order_import'))")

    @api.model
    def _run_one(self, record, api_):
        """Process one package in its own savepoint; never lets one record stop the import."""
        erp = self.env["stokzone.erp"]
        try:
            with self.env.cr.savepoint():
                record._process(api_)
        except Exception as error:  # noqa: BLE001 - recorded on the package, retried later
            text = erp._error_text(error) if isinstance(error, StokzoneApiError) else str(error)
            record.write({"state": "error", "issue": (text or repr(error))[:2000],
                          "attempts": record.attempts + 1})
            return False
        # The order number is sent outside the sale's savepoint: a failure there must not undo
        # the confirmed sale (it is retried on the next run).
        try:
            with self.env.cr.savepoint():
                record._send_order_number(api_)
        except Exception as error:  # noqa: BLE001
            text = erp._error_text(error) if isinstance(error, StokzoneApiError) else str(error)
            record.issue = _("Order number not sent to Stokzone yet: %s") % (text or repr(error))[:500]
        return True

    @api.model
    def _retry_failed(self, commit=False, limit=20):
        """Packages that failed (network, quota, missing scope...) are tried again, at most
        MAX_ATTEMPTS times; confirmed sales whose order number did not reach Stokzone too."""
        api_ = self.env["stokzone.erp"]._api()
        records = self.search([("state", "=", "error"), ("attempts", "<", MAX_ATTEMPTS)], limit=limit)
        if self.env["stokzone.erp"]._flag("send_order_number"):
            records |= self.search([("state", "=", "sale"), ("external_number_sent", "=", False),
                                    ("sale_order_id.state", "=", "sale")], limit=limit)
        for record in records:
            self._run_one(record, api_)
        if commit and records:
            self.env.cr.commit()  # pylint: disable=invalid-commit
        return len(records)

    @api.model
    def _import_pages_locked(self, commit=False, pages=PAGES_PER_RUN):
        erp = self.env["stokzone.erp"]
        since, since_id = self._since()
        if not since:
            erp._c()._log("warning", _("Choose the date to import Stokzone orders from."))
            return 0
        api_ = erp._api()
        done = 0
        for _page in range(pages):
            try:
                page = api_.order_page(since, since_id, erp._get("store_filter") or None)
            except StokzoneApiError as error:
                erp._c()._log("error", _("Stokzone orders could not be read: %s") % erp._error_text(error))
                return done
            items = [i for i in page.get("items") or [] if isinstance(i, dict) and i.get("id")]
            for item in items:
                try:
                    with self.env.cr.savepoint():
                        record = self._upsert(item)
                except Exception as error:  # noqa: BLE001 - a malformed row must not block the cursor
                    erp._c()._log("error", _("Stokzone package %s could not be read: %s")
                                  % (item.get("id"), str(error)[:300]))
                    continue
                self._run_one(record, api_)
                done += 1
            nxt, nxt_id = page.get("next_since"), page.get("next_since_id")
            if items and nxt:
                since, since_id = nxt, nxt_id
                erp._put("cursor_since", nxt)
                erp._put("cursor_id", nxt_id or False)
            if commit:
                self.env.cr.commit()  # pylint: disable=invalid-commit - one page at a time
            if not page.get("has_more") or not items:
                break
        return done

    @api.model
    def _revision_of(self, data):
        keys = ("status", "total_amount", "currency", "items")
        raw = json.dumps({k: data.get(k) for k in keys}, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    @api.model
    def _company(self):
        cid = self.env["stokzone.connector"]._get("company_id")
        company = self.env["res.company"].browse(int(cid)).exists() if cid else self.env["res.company"]
        return company or self.env.company

    @api.model
    def _upsert(self, data):
        company = self._company()
        record = self.search([("remote_id", "=", str(data["id"])), ("company_id", "=", company.id)], limit=1)
        values = {
            "remote_id": str(data["id"]),
            "company_id": company.id,
            "platform": _t(data.get("platform"), 64),
            "integration_id": _t(data.get("integration_id"), 64) or False,
            "store_name": _t(data.get("store_name")) or False,
            "order_number": _t(data.get("platform_order_id")) or str(data["id"]),
            "package_number": _t(data.get("shipment_package_id")) or False,
            "remote_status": _t(data.get("status"), 64).lower(),
            "payment_status": _t(data.get("payment_status"), 64) or False,
            "payment_method": _t(data.get("payment_method_label") or data.get("payment_method"), 64) or False,
            "currency_code": _t(data.get("currency") or "TRY", 3).upper(),
            "total": _f(data.get("total_amount")),
            "customer_name": _t(data.get("customer_name")) or False,
            "customer_email": _t(data.get("customer_email")) or False,
            "remote_updated_at": _t(data.get("updated_at"), 64) or False,
        }
        if isinstance(data.get("items"), list):
            values["revision"] = self._revision_of(data)
        if data.get("order_date"):
            try:
                values["order_date"] = fields.Datetime.to_datetime(str(data["order_date"])[:19].replace("T", " "))
            except ValueError:
                pass
        if record:
            if values.get("revision") and record.revision != values["revision"]:
                values["detail_loaded"] = False
            record.write(values)
        else:
            record = self.create(values)
        if isinstance(data.get("items"), list):
            record._set_lines(data["items"])
        return record

    def _set_lines(self, items):
        self.ensure_one()
        commands = [(5, 0, 0)]
        for item in items:
            if not isinstance(item, dict):
                continue
            commands.append((0, 0, {
                "remote_line_id": _t(item.get("id"), 64),
                "name": _t(item.get("product_name") or item.get("sku") or "-", 500),
                "sku": _t(item.get("sku")) or False,
                "barcode": _t(item.get("barcode")) or False,
                "remote_variant_id": _t(item.get("variant_id"), 64) or False,
                "quantity": _f(item.get("quantity")),
                "unit_price": _f(item.get("unit_price")),
                "tax_rate": _f(item.get("tax_rate")) if item.get("tax_rate") is not None else -1.0,
                "line_total": _f(item.get("line_total")),
            }))
        self.line_ids = commands

    def _load_detail(self, api_):
        self.ensure_one()
        detail = api_.order(self.remote_id)
        if not isinstance(detail, dict) or str(detail.get("id")) != self.remote_id:
            raise UserError(_("The Stokzone package could not be verified."))
        self._upsert(detail)
        address = detail.get("shipping_address") if isinstance(detail.get("shipping_address"), dict) else {}
        if detail.get("country_code") and not address.get("country_code"):
            address = dict(address, country_code=detail["country_code"])
        self.write({
            "shipping_cost": _f(detail.get("shipping_cost")),
            "discount_amount": _f(detail.get("discount_amount")),
            "tax_amount": _f(detail.get("tax_amount")),
            "customer_phone": _t(detail.get("customer_phone") or address.get("phone"), 64) or False,
            "shipping_method": _t(detail.get("shipping_method")) or False,
            "tracking_number": _t(detail.get("tracking_number")) or False,
            "address_json": json.dumps(address, ensure_ascii=False) if address else False,
            "detail_loaded": True,
        })

    # ------------------------------------------------------------------ decide
    def _sale_statuses(self):
        raw = self.env["stokzone.erp"]._get("sale_statuses") or "pending,processing"
        return {s.strip().lower() for s in raw.split(",") if s.strip()}

    def _profile(self):
        self.ensure_one()
        return self.env["stokzone.erp.channel"]._for(self.platform, self.integration_id, self.company_id)

    def _process(self, api_):
        self.ensure_one()
        erp = self.env["stokzone.erp"]
        sale = self.sale_order_id
        status = (self.remote_status or "").lower()
        if (self.platform or "").lower() == "odoo" and not sale:
            # Odoo's own (website / POS) orders reach Stokzone as platform "odoo": importing
            # them back would duplicate the original Odoo order.
            self.write({"state": "skipped", "issue": _("This order comes from Odoo itself.")})
            return False
        if status in ("cancelled", "canceled"):
            return self._handle_cancel()
        if sale and sale.state not in ("draft", "sent", "cancel"):
            if sale.stokzone_erp_revision and self.revision and sale.stokzone_erp_revision != self.revision:
                self._activity(sale, _("The Stokzone order changed after confirmation"))
            if self.state == "error":
                self.write({"state": "sale", "issue": False})
            return True
        if sale and sale.state == "cancel":
            return False
        if not sale and status not in self._sale_statuses():
            self.write({"state": "skipped",
                        "issue": _("Status '%s' does not create a sale (see the settings).") % status})
            return False
        if sale and sale.stokzone_erp_revision == self.revision and self.state == "sale":
            return False
        if not self.detail_loaded:
            self._load_detail(api_)
        self._prepare_sale()
        if self.state == "sale" and self.sale_order_id.state in ("draft", "sent"):
            if self._profile()._decide("auto_confirm", erp._flag("auto_confirm")):
                self.sale_order_id.with_context(stokzone_erp_confirm=True).action_confirm()
        return True

    def _handle_cancel(self):
        sale = self.sale_order_id
        if not sale:
            self.write({"state": "cancelled", "issue": False})
            return False
        if sale.state == "cancel":
            self.state = "cancelled"
            return False
        delivered = any(p.state == "done" for p in sale.picking_ids)
        invoiced = any(m.state == "posted" for m in sale.invoice_ids)
        auto = self._profile()._decide("auto_cancel", self.env["stokzone.erp"]._flag("auto_cancel"))
        if auto and not delivered and not invoiced:
            sale._action_cancel()
            self.write({"state": "cancelled", "issue": False})
            return True
        self.write({"state": "review",
                    "issue": _("The marketplace cancelled this order. Cancel or return it in Odoo.")})
        self._activity(sale, _("Marketplace cancelled the order"))
        return False

    def _activity(self, record, summary):
        user = self.env["stokzone.erp"]._record("res.users", "operator_id")
        if not user or not hasattr(record, "activity_schedule"):
            return
        if record.activity_ids.filtered(lambda a: a.summary == summary and a.user_id == user):
            return
        record.activity_schedule("mail.mail_activity_data_todo", user_id=user.id, summary=summary)

    def _send_order_number(self, api_):
        self.ensure_one()
        sale = self.sale_order_id
        if (self.external_number_sent or not sale or sale.state != "sale"
                or not self.env["stokzone.erp"]._flag("send_order_number")):
            return False
        api_.set_external_order_number(self.remote_id, sale.name)
        self.external_number_sent = True
        return True

    # ------------------------------------------------------------------ partner / address
    def _address(self):
        try:
            data = json.loads(self.address_json or "{}")
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _resolve_partner(self):
        self.ensure_one()
        if self.partner_id:
            return self.partner_id, None
        partners = self.env["res.partner"].with_context(active_test=False)
        email = email_normalize(self.customer_email or "") or False
        phone = (self.customer_phone or "").strip()
        base = [("parent_id", "=", False), ("company_id", "in", [False, self.company_id.id])]
        candidates = partners.browse()
        if email:
            candidates = partners.search(base + [("email_normalized", "=", email)], limit=2)
        if not candidates and sum(c.isdigit() for c in phone) >= 7:
            candidates = partners.search(base + [("phone", "=", phone)], limit=2)
        if len(candidates) > 1:
            return None, _("More than one contact matches this customer. Choose the customer on the package.")
        if candidates and not candidates.active:
            return None, _("The matching contact is archived. Choose the customer on the package.")
        if candidates:
            return candidates, None
        name = self.customer_name or self._address().get("full_name")
        if not name:
            return None, _("The customer name is missing. Choose the customer on the package.")
        return partners.create({"name": name, "email": email or False, "phone": phone or False}), None

    def _delivery_partner(self, partner):
        data = self._address()
        street = _t(data.get("address"))
        if not street:
            return partner
        values = {
            "parent_id": partner.id, "type": "delivery",
            "name": _t(data.get("full_name")) or partner.name,
            "street": street,
            "street2": " ".join(x for x in (_t(data.get("neighborhood")), _t(data.get("district"))) if x) or False,
            "city": _t(data.get("city")) or False,
            "zip": _t(data.get("postal_code"), 24) or False,
        }
        code = _t(data.get("country_code"), 2).upper()
        if code:
            values["country_id"] = self.env["res.country"].search([("code", "=", code)], limit=1).id or False
        existing = self.env["res.partner"].search([(k, "=", v) for k, v in values.items()], limit=1)
        if existing:
            return existing
        values["phone"] = _t(data.get("phone"), 64) or False
        return self.env["res.partner"].create(values)

    # ------------------------------------------------------------------ sale
    def _tags(self):
        Tag = self.env["crm.tag"]
        result = Tag.browse()
        for label in ("E-ticaret", PLATFORM_NAMES.get((self.platform or "").lower(), self.platform or "")):
            if label:
                result |= Tag.search([("name", "=", label)], limit=1) or Tag.create({"name": label})
        return result

    def _pricelist(self, profile):
        pricelist = profile.pricelist_id or self.env["stokzone.erp"]._record("product.pricelist", "pricelist_id")
        if pricelist and pricelist.currency_id.name == self.currency_code:
            return pricelist
        return self.env["product.pricelist"].search([
            ("currency_id.name", "=", self.currency_code),
            ("company_id", "in", [False, self.company_id.id])], limit=1)

    def _warehouse(self, profile):
        if profile.warehouse_id:
            return profile.warehouse_id
        wid = self.env["stokzone.connector"]._get("warehouse_id")
        warehouse = self.env["stock.warehouse"].browse(int(wid)).exists() if wid else self.env["stock.warehouse"]
        return warehouse or self.env["stock.warehouse"].search([("company_id", "=", self.company_id.id)], limit=1)

    def _sale_values(self, partner, delivery, profile, pricelist, lines):
        values = {
            "partner_id": partner.id,
            "partner_invoice_id": partner.id,
            "partner_shipping_id": delivery.id,
            "company_id": self.company_id.id,
            "client_order_ref": self.order_number,
            "origin": "%s%s / %s" % (ORIGIN_PREFIX, self.platform, self.package_number or self.order_number),
            "pricelist_id": pricelist.id,
            "tag_ids": [(6, 0, self._tags().ids)],
            "stokzone_erp_order_id": self.id,
            "stokzone_erp_revision": self.revision,
            "order_line": lines,
        }
        team = profile.team_id or self.env.ref("stokzone_connector_erp.crm_team_stokzone",
                                               raise_if_not_found=False)
        if team:
            values["team_id"] = team.id
        warehouse = self._warehouse(profile)
        if warehouse:
            values["warehouse_id"] = warehouse.id
        if profile.journal_id and "journal_id" in self.env["sale.order"]._fields:
            values["journal_id"] = profile.journal_id.id
        return values

    def _sale_extra_values(self, profile):
        """Hook for bridge modules (carrier on the sale)."""
        return {}

    def _prepare_sale(self):
        self.ensure_one()
        erp = self.env["stokzone.erp"]
        partner, problem = self._resolve_partner()
        if problem:
            self.write({"state": "review", "issue": problem})
            return False
        profile = self._profile()
        pricelist = self._pricelist(profile)
        if not pricelist:
            self.write({"state": "review", "issue": _(
                "No pricelist in %s. Create one or choose it on the channel profile.") % self.currency_code})
            return False
        issues, lines = [], []
        for line in self.line_ids:
            product, why = line._resolve_product()
            if not product:
                issues.append(why)
                lines.append((0, 0, {"display_type": "line_note", "name": why}))
                continue
            vals = {"product_id": product.id, "product_uom_qty": line.quantity, "price_unit": line.unit_price,
                    "stokzone_remote_line_id": line.remote_line_id}
            if profile.analytic_account_id:
                vals["analytic_distribution"] = {str(profile.analytic_account_id.id): 100}
            lines.append((0, 0, vals))
        for kind, amount, key in (("shipping", self.shipping_cost, "shipping_product_id"),
                                  ("discount", -self.discount_amount, "discount_product_id")):
            if not amount:
                continue
            product = erp._record("product.product", key)
            if not product:
                if kind == "shipping":
                    issues.append(_("Shipping cost %.2f: choose a shipping service product in the settings.") % amount)
                continue
            lines.append((0, 0, {"product_id": product.id, "product_uom_qty": 1, "price_unit": amount,
                                 "stokzone_charge": kind}))
        delivery = self._delivery_partner(partner)
        sale = self.sale_order_id
        values = self._sale_values(partner, delivery, profile, pricelist, lines)
        values.update(self._sale_extra_values(profile))
        if sale:
            values["order_line"] = [(5, 0, 0)] + lines
            sale.write(values)
        else:
            sale = self.env["sale.order"].with_company(self.company_id).create(values)
        sale._stokzone_apply_tax_mode(erp._get("import_tax_mode") or "tax_included")
        if not issues:
            issues = sale._stokzone_compare(self)
        self.write({"partner_id": partner.id, "sale_order_id": sale.id,
                    "state": "review" if issues else "sale",
                    "issue": "\n".join(issues) or False})
        if issues:
            self._activity(sale, _("Check the Stokzone order"))
        return sale

    # ------------------------------------------------------------------ buttons
    def action_prepare_sale(self):
        api_ = self.env["stokzone.erp"]._api()
        for rec in self:
            if rec.sale_order_id and rec.sale_order_id.state not in ("draft", "sent"):
                raise UserError(_("The sale is already confirmed; change it in Odoo."))
            if not rec.detail_loaded:
                rec._load_detail(api_)
            rec._prepare_sale()
        return True

    def action_mark_reviewed(self):
        """The operator checked the sale draft: it may now be confirmed."""
        for rec in self.filtered(lambda r: r.state in ("review", "error") and r.sale_order_id):
            rec.write({"state": "sale", "issue": False})
        return True

    def action_open_sale(self):
        self.ensure_one()
        if not self.sale_order_id:
            raise UserError(_("No sales order yet."))
        return {"type": "ir.actions.act_window", "res_model": "sale.order",
                "res_id": self.sale_order_id.id, "view_mode": "form"}

    @api.model
    def action_import_now(self):
        if not self.env["stokzone.erp"]._odoo_manages("orders"):
            raise UserError(_("Orders are processed in Stokzone (management mode). Nothing to import."))
        count = self._import_pages(commit=False)
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Stokzone", "type": "info",
                           "message": _("%s package(s) read from Stokzone.") % count}}


class StokzoneErpOrderLine(models.Model):
    _name = "stokzone.erp.order.line"
    _description = "Stokzone package line"

    order_id = fields.Many2one("stokzone.erp.order", required=True, ondelete="cascade", index=True)
    remote_line_id = fields.Char(string="Stokzone line id")
    name = fields.Char(required=True)
    sku = fields.Char(string="SKU")
    barcode = fields.Char()
    remote_variant_id = fields.Char()
    quantity = fields.Float()
    unit_price = fields.Float(digits="Product Price")
    tax_rate = fields.Float(default=-1.0, help="-1 = not given by the marketplace")
    line_total = fields.Float(digits="Product Price")

    def _resolve_product(self):
        self.ensure_one()
        Product = self.env["product.product"]
        base = [("sale_ok", "=", True), ("company_id", "in", [False, self.order_id.company_id.id])]
        for field, value in (("default_code", self.sku), ("barcode", self.barcode),
                             ("barcode", self.sku), ("default_code", self.barcode)):
            if not value:
                continue
            found = Product.search(base + [(field, "=", value)], limit=2)
            if len(found) == 1:
                return found, None
            if len(found) > 1:
                return None, _("%(name)s: more than one Odoo product has %(value)s.") % {
                    "name": self.name, "value": value}
        return None, _("%(name)s (SKU %(sku)s, barcode %(barcode)s): no Odoo product with this SKU or barcode.") % {
            "name": self.name, "sku": self.sku or "-", "barcode": self.barcode or "-"}


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def action_confirm(self):
        # A package waiting for review (unknown product, total mismatch, cancelled on the
        # marketplace...) must not be confirmed by accident: review it on the package first.
        if not self.env.context.get("stokzone_erp_confirm"):
            blocked = self.filtered(lambda o: o.stokzone_erp_order_id.state in ("review", "error"))
            if blocked:
                raise UserError(_("Review the Stokzone package first (Sales > Stokzone > Packages): %s")
                                % ", ".join(blocked.mapped("name")))
        return super().action_confirm()

    stokzone_erp_order_id = fields.Many2one("stokzone.erp.order", readonly=True, copy=False, index=True,
                                            string="Stokzone package")
    stokzone_erp_revision = fields.Char(readonly=True, copy=False)

    def _stokzone_apply_tax_mode(self, mode):
        """Marketplace unit prices are usually tax included. Convert them to what the line's
        taxes expect (percent taxes only; anything else is caught by the total check)."""
        if mode not in ("tax_included", "tax_excluded"):
            return
        tfield = "tax_ids" if "tax_ids" in self.env["sale.order.line"]._fields else "tax_id"
        for line in self.order_line.filtered(lambda l: not l.display_type and l.product_id):
            taxes = line[tfield]
            if not taxes or any(t.amount_type != "percent" for t in taxes):
                continue
            rate = sum(taxes.mapped("amount")) / 100.0
            included = all(taxes.mapped("price_include"))
            excluded = not any(taxes.mapped("price_include"))
            if mode == "tax_included" and excluded:
                line.price_unit = line.price_unit / (1 + rate)
            elif mode == "tax_excluded" and included:
                line.price_unit = line.price_unit * (1 + rate)

    def _stokzone_compare(self, package):
        """Differences between this sale and its Stokzone package (empty list = verified)."""
        self.ensure_one()
        issues = []
        if self.currency_id.name != package.currency_code:
            issues.append(_("Currency %(odoo)s differs from the order currency %(src)s.") % {
                "odoo": self.currency_id.name, "src": package.currency_code})
        sold = self.order_line.filtered(lambda l: not l.display_type and l.stokzone_remote_line_id)
        if len(sold) != len(package.line_ids):
            issues.append(_("Not every order line could be matched to an Odoo product."))
        source = {l.remote_line_id: l for l in package.line_ids}
        for line in sold:
            src = source.get(line.stokzone_remote_line_id)
            if src and abs(line.product_uom_qty - src.quantity) > 0.0001:
                issues.append(_("%s: quantity differs from the marketplace.") % line.name)
        tolerance = max(0.05, 0.01 * len(self.order_line))
        if package.total and abs(self.amount_total - package.total) > tolerance:
            issues.append(_("Odoo total %(odoo).2f differs from the marketplace total %(src).2f. "
                            "Check taxes, discounts and shipping.") % {"odoo": self.amount_total,
                                                                         "src": package.total})
        return issues


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    stokzone_remote_line_id = fields.Char(readonly=True, copy=False)
    stokzone_charge = fields.Selection([("shipping", "Shipping"), ("discount", "Discount")],
                                       readonly=True, copy=False)
