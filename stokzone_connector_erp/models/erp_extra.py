# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Operations added in 1.0.6 (Stokzone Web API v1 - https://developers.stokzone.com/api-reference):

* Order recovery: re-read ONE Stokzone package, or every package changed in a window of at
  most 31 days. The regular import cursor is never moved; existing packages are updated,
  never duplicated (same `_upsert` / `_run_one` path as the scheduled import).
* Listing status: `GET /products/{sku}/sync-status` - last stock/price sent to each marketplace
  listing and its result. Read only; Stokzone makes no marketplace request for it.
* Create in Stokzone: `POST /products` from Odoo product templates (variable card with up to
  100 variants). Opens at zero stock; stock is published separately. 409 = SKU already exists.
* Returns: `GET /returns` (+ detail) are listed in Odoo and linked to the package and sale.
  Return decisions stay a marketplace operation; Odoo documents (return picking, credit note)
  are created the standard way.
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..client import StokzoneApiError

_logger = logging.getLogger(__name__)

RANGE_DAYS = 31
RANGE_PAGES = 40
MAX_VARIANTS = 100
STATUSES = [("queued", "Queued"), ("sent", "Sent"), ("confirmed", "Confirmed"), ("failed", "Failed"),
            ("not_found", "Listing not found"), ("never_sent", "Never sent")]
RETURN_STATES = [("PENDING", "Pending"), ("APPROVED", "Approved"), ("REJECTED", "Rejected"),
                 ("COMPLETED", "Completed"), ("CANCELLED", "Cancelled")]
RETURN_PAGES = 10
RETURN_DETAILS_PER_RUN = 50


def _dt(value):
    """ISO-8601 from the API -> naive UTC datetime for Odoo (None when empty or unreadable)."""
    if not value:
        return False
    try:
        return fields.Datetime.to_datetime(str(value)[:19].replace("T", " "))
    except ValueError:
        return False


def _note(message, kind="info"):
    return {"type": "ir.actions.client", "tag": "display_notification",
            "params": {"title": "Stokzone", "type": kind, "message": message, "sticky": kind != "success"}}


# ---------------------------------------------------------------------- order recovery
class StokzoneErpRecover(models.TransientModel):
    _name = "stokzone.erp.recover"
    _description = "Stokzone Connector - order recovery"

    mode = fields.Selection([("package", "One package"), ("range", "Changed in a period")],
                            default="package", required=True)
    remote_id = fields.Char(string="Stokzone package id")
    date_from = fields.Datetime(string="Changed after")
    date_to = fields.Datetime(string="Changed before")
    platform = fields.Char(string="Only this marketplace", help="Optional, e.g. trendyol")
    status = fields.Char(string="Only this Stokzone status", help="Optional, e.g. processing")

    def _check(self):
        self.ensure_one()
        erp = self.env["stokzone.erp"]
        if not erp._ready("orders"):
            raise UserError(_("Order recovery works when Odoo processes marketplace orders "
                              "(Settings > Stokzone > Management mode) in the live database."))
        if self.mode == "package" and not (self.remote_id or "").strip():
            raise UserError(_("Enter the Stokzone package id."))
        if self.mode == "range":
            if not self.date_from or not self.date_to or self.date_to <= self.date_from:
                raise UserError(_("Choose a start and an end date (end after start)."))
            if self.date_to - self.date_from > timedelta(days=RANGE_DAYS):
                raise UserError(_("The period can be at most %s days.") % RANGE_DAYS)

    def _wanted(self, item):
        if self.platform and (item.get("platform") or "").lower() != self.platform.strip().lower():
            return False
        if self.status and (item.get("status") or "").lower() != self.status.strip().lower():
            return False
        return True

    def action_run(self):
        self._check()
        erp = self.env["stokzone.erp"]
        Order = self.env["stokzone.erp.order"]
        api_ = erp._api()
        # The scheduled import holds the same lock: never read the same package twice at once.
        self.env.cr.execute("SELECT pg_try_advisory_lock(hashtext('stokzone_erp_order_import'))")
        if not self.env.cr.fetchone()[0]:
            raise UserError(_("An order import is running. Try again in a minute."))
        try:
            done = self._run_package(api_, Order) if self.mode == "package" else self._run_range(api_, Order)
        finally:
            self.env.cr.execute("SELECT pg_advisory_unlock(hashtext('stokzone_erp_order_import'))")
        return _note(_("%s Stokzone package(s) re-read.") % done, "success")

    def _run_package(self, api_, Order):
        try:
            detail = api_.order(self.remote_id.strip())
        except StokzoneApiError as error:
            raise UserError(self.env["stokzone.erp"]._error_text(error)) from None
        if not isinstance(detail, dict) or not detail.get("id"):
            raise UserError(_("The Stokzone package could not be read."))
        record = Order._upsert(detail)
        record.detail_loaded = False
        Order._run_one(record, api_)
        return 1

    def _run_range(self, api_, Order):
        erp = self.env["stokzone.erp"]
        since = self.date_from.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        since_id = None
        done = 0
        for _page in range(RANGE_PAGES):
            try:
                page = api_.order_page(since, since_id, erp._get("store_filter") or None)
            except StokzoneApiError as error:
                raise UserError(erp._error_text(error)) from None
            items = [i for i in page.get("items") or [] if isinstance(i, dict) and i.get("id")]
            for item in items:
                changed = _dt(item.get("updated_at"))
                if changed and changed > self.date_to:
                    return done
                if not self._wanted(item):
                    continue
                with self.env.cr.savepoint():
                    record = Order._upsert(item)
                Order._run_one(record, api_)
                done += 1
            nxt = page.get("next_since")
            if not items or not nxt or not page.get("has_more"):
                break
            since, since_id = nxt, page.get("next_since_id")
        return done


# ---------------------------------------------------------------------- listing status
class StokzoneErpListingStatus(models.TransientModel):
    _name = "stokzone.erp.listing.status"
    _description = "Stokzone Connector - listing status"

    product_id = fields.Many2one("product.product", readonly=True)
    sku = fields.Char(readonly=True)
    stock = fields.Integer(readonly=True, string="Stock in Stokzone")
    price = fields.Float(readonly=True, string="Price in Stokzone", digits="Product Price")
    queued = fields.Boolean(readonly=True, string="Waiting in the Stokzone queue")
    message = fields.Char(readonly=True)
    line_ids = fields.One2many("stokzone.erp.listing.status.line", "status_id", readonly=True)


class StokzoneErpListingStatusLine(models.TransientModel):
    _name = "stokzone.erp.listing.status.line"
    _description = "Stokzone Connector - listing status line"

    status_id = fields.Many2one("stokzone.erp.listing.status", ondelete="cascade")
    platform = fields.Char(string="Marketplace")
    store_name = fields.Char(string="Store")
    platform_sku = fields.Char(string="Marketplace SKU")
    is_active = fields.Boolean(string="Active")
    last_sent_stock = fields.Integer(string="Last stock sent")
    stock_sent_at = fields.Datetime(string="Stock sent at")
    stock_status = fields.Selection(STATUSES, string="Stock result")
    last_sent_price = fields.Float(string="Last price sent", digits="Product Price")
    price_sent_at = fields.Datetime(string="Price sent at")
    price_status = fields.Selection(STATUSES, string="Price result")
    error = fields.Char()


class ProductProduct(models.Model):
    _inherit = "product.product"

    def action_stokzone_listing_status(self):
        self.ensure_one()
        if not self.default_code:
            raise UserError(_("The product needs an internal reference (SKU) used in Stokzone."))
        erp = self.env["stokzone.erp"]
        values = {"product_id": self.id, "sku": self.default_code}
        try:
            data = erp._api().sync_status(self.default_code)
        except StokzoneApiError as error:
            values["message"] = (_("This SKU is not in Stokzone.") if error.code == 404
                                 else erp._error_text(error))
            data = {}
        known = dict(STATUSES)
        lines = []
        for row in data.get("listings") or []:
            if not isinstance(row, dict):
                continue
            lines.append((0, 0, {
                "platform": row.get("platform"), "store_name": row.get("store_name"),
                "platform_sku": row.get("platform_sku"), "is_active": bool(row.get("is_active")),
                "last_sent_stock": row.get("last_sent_stock") or 0, "stock_sent_at": _dt(row.get("stock_sent_at")),
                "stock_status": row.get("stock_status") if row.get("stock_status") in known else False,
                "last_sent_price": row.get("last_sent_price") or 0.0, "price_sent_at": _dt(row.get("price_sent_at")),
                "price_status": row.get("price_status") if row.get("price_status") in known else False,
                "error": (row.get("error") or "")[:250] or False,
            }))
        if data:
            values.update({"stock": data.get("stock") or 0, "price": data.get("price") or 0.0,
                           "queued": bool(data.get("stock_queued") or data.get("price_queued")),
                           "message": (data.get("last_error") or "")[:250] or (
                               False if lines else _("No marketplace listing is linked to this SKU yet."))})
        values["line_ids"] = lines
        wizard = self.env["stokzone.erp.listing.status"].create(values)
        return {"type": "ir.actions.act_window", "res_model": "stokzone.erp.listing.status",
                "res_id": wizard.id, "view_mode": "form", "target": "new",
                "name": _("Stokzone listing status")}


# ---------------------------------------------------------------------- create in Stokzone
class ProductTemplate(models.Model):
    _inherit = "product.template"

    stokzone_product_id = fields.Char(copy=False, readonly=True, string="Stokzone product id")
    stokzone_create_error = fields.Char(copy=False, readonly=True, string="Stokzone create answer")

    def _stokzone_payload(self):
        """Body of POST /products, or raise UserError with the reason it cannot be sent."""
        self.ensure_one()
        variants = self.product_variant_ids.filtered("active")
        if not variants:
            raise UserError(_("No active variant."))
        if len(variants) > MAX_VARIANTS:
            raise UserError(_("At most %s variants can be sent on one card.") % MAX_VARIANTS)
        skus = [v.default_code for v in variants]
        if not all(skus):
            raise UserError(_("Every variant needs an internal reference (SKU)."))
        if len(set(skus)) != len(skus):
            raise UserError(_("Variant internal references must be different."))
        prices = self.env["stokzone.erp.sync"]._price_values(variants)
        erp = self.env["stokzone.erp"]
        pricelist = erp._record("product.pricelist", "pricelist_id")
        currency = (pricelist.currency_id or self.currency_id or self.env.company.currency_id).name
        taxes = self.taxes_id.filtered(lambda t: t.amount_type == "percent"
                                       and (not t.company_id or t.company_id == self.env.company))
        tax_rate = taxes.amount if len(taxes) == 1 else None
        if tax_rate is not None and tax_rate not in (0, 1, 10, 20):
            tax_rate = None
        body = {"name": self.name, "price": prices[variants[0].id], "stock": 0, "currency": currency}
        if tax_rate is not None:
            body["tax_rate"] = tax_rate
        lines = self.attribute_line_ids.filtered(lambda l: l.attribute_id.create_variant != "no_variant")
        if len(variants) == 1 and not lines:
            body.update({"sku": variants.default_code, "barcode": variants.barcode or None})
            return body
        if self.default_code:
            body["sku"] = self.default_code
        options, rows = {}, []
        for variant in variants:
            values = {}
            for ptav in variant.product_template_attribute_value_ids:
                if ptav.attribute_id.create_variant == "no_variant":
                    continue
                values[ptav.attribute_id.name] = ptav.name
                options.setdefault(ptav.attribute_id.name, [])
                if ptav.name not in options[ptav.attribute_id.name]:
                    options[ptav.attribute_id.name].append(ptav.name)
            rows.append({"sku": variant.default_code, "barcode": variant.barcode or None,
                         "price": prices[variant.id], "stock": 0, "option_values": values})
        body["options"] = [{"name": k, "values": v} for k, v in options.items()]
        body["variants"] = rows
        return body

    def action_stokzone_create_product(self):
        erp = self.env["stokzone.erp"]
        if not erp._bound_here():
            raise UserError(_("This database is not the one the Stokzone connection was set up in "
                              "(Settings > Stokzone); nothing is written to Stokzone from a copy."))
        api_ = erp._api()
        uuid = (erp._db_identity().split("|")[-1] or "db")[:12]
        created = exists = failed = 0
        for template in self:
            if template.stokzone_product_id:
                exists += 1
                continue
            try:
                body = template._stokzone_payload()
                answer = api_.create_product(body, idempotency_key="odoo-create-%s-%s" % (uuid, template.id))
            except UserError as error:
                template.stokzone_create_error = str(error.args[0] if error.args else error)[:250]
                failed += 1
                continue
            except StokzoneApiError as error:
                if error.code == 409:
                    template.stokzone_create_error = _("This SKU already exists in Stokzone.")
                    exists += 1
                else:
                    template.stokzone_create_error = erp._error_text(error)[:250]
                    failed += 1
                continue
            template.write({"stokzone_product_id": str((answer or {}).get("id") or "") or False,
                            "stokzone_create_error": False})
            created += 1
        return _note(_("Created in Stokzone: %(c)s · already there: %(e)s · not sent: %(f)s "
                       "(see the Stokzone answer on the product).") % {"c": created, "e": exists, "f": failed},
                     "success" if not failed else "warning")


# ---------------------------------------------------------------------- returns
class StokzoneErpReturn(models.Model):
    _name = "stokzone.erp.return"
    _description = "Stokzone marketplace return"
    _order = "requested_at desc, id desc"
    _rec_name = "platform_return_id"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    remote_id = fields.Char(required=True, index=True, readonly=True, string="Stokzone id")
    platform = fields.Char(readonly=True, string="Marketplace")
    platform_return_id = fields.Char(readonly=True, string="Return no")
    platform_order_id = fields.Char(readonly=True, string="Marketplace order no")
    remote_order_id = fields.Char(readonly=True, string="Stokzone package id")
    erp_order_id = fields.Many2one("stokzone.erp.order", readonly=True, string="Package", ondelete="set null")
    sale_order_id = fields.Many2one(related="erp_order_id.sale_order_id", string="Sale")
    status = fields.Selection(RETURN_STATES, readonly=True)
    platform_status = fields.Char(readonly=True, string="Marketplace status")
    reason = fields.Char(readonly=True)
    refund_amount = fields.Float(readonly=True, digits="Product Price")
    currency_code = fields.Char(readonly=True, string="Currency")
    customer_name = fields.Char(readonly=True)
    requested_at = fields.Datetime(readonly=True)
    completed_at = fields.Datetime(readonly=True)
    cargo_provider = fields.Char(readonly=True, string="Return carrier")
    cargo_tracking_no = fields.Char(readonly=True, string="Return tracking no")
    items_text = fields.Text(readonly=True, string="Returned items")
    detail_loaded = fields.Boolean(readonly=True, copy=False)

    def init(self):
        self.env.cr.execute("CREATE UNIQUE INDEX IF NOT EXISTS stokzone_erp_return_company_remote_uniq "
                            "ON stokzone_erp_return (company_id, remote_id)")

    @api.model
    def _cron_returns(self):
        if not self.env["stokzone.erp"]._ready("orders"):
            return False
        return self._fetch(commit=True)

    @api.model
    def action_fetch_now(self):
        if not self.env["stokzone.erp"]._ready("orders"):
            raise UserError(_("Returns are listed when Odoo processes marketplace orders "
                              "(Settings > Stokzone > Management mode) in the live database."))
        done = self._fetch()
        return _note(_("%s Stokzone return(s) read.") % done, "success")

    @api.model
    def _fetch(self, commit=False):
        erp = self.env["stokzone.erp"]
        api_ = erp._api()
        company = self.env["stokzone.erp.order"]._company()
        done = 0
        for page_no in range(RETURN_PAGES):
            try:
                page = api_.return_page(offset=page_no * 50, limit=50)
            except StokzoneApiError as error:
                erp._c()._log("error", _("Stokzone returns could not be read: %s") % erp._error_text(error))
                break
            items = [i for i in page.get("items") or [] if isinstance(i, dict) and i.get("id")]
            for item in items:
                with self.env.cr.savepoint():
                    self._upsert(item, company)
                done += 1
            if commit:
                self.env.cr.commit()  # pylint: disable=invalid-commit - one page at a time
            if len(items) < 50:
                break
        for record in self.search([("detail_loaded", "=", False), ("company_id", "=", company.id)],
                                  limit=RETURN_DETAILS_PER_RUN):
            try:
                with self.env.cr.savepoint():
                    record._load_items(api_)
            except StokzoneApiError:
                continue
        return done

    @api.model
    def _upsert(self, data, company):
        record = self.search([("remote_id", "=", str(data["id"])), ("company_id", "=", company.id)], limit=1)
        status = (data.get("status") or "").upper()
        values = {
            "remote_id": str(data["id"]), "company_id": company.id,
            "platform": data.get("platform") or False,
            "platform_return_id": data.get("platform_return_id") or str(data["id"]),
            "platform_order_id": data.get("platform_order_id") or False,
            "remote_order_id": data.get("order_id") or False,
            "status": status if status in dict(RETURN_STATES) else False,
            "platform_status": (data.get("platform_status") or "")[:128] or False,
            "reason": (data.get("reason") or "")[:250] or False,
            "refund_amount": float(data.get("refund_amount") or 0.0),
            "currency_code": (data.get("currency") or "")[:3] or False,
            "customer_name": data.get("customer_name") or False,
            "requested_at": _dt(data.get("requested_at")),
            "completed_at": _dt(data.get("completed_at")),
        }
        if values["remote_order_id"]:
            package = self.env["stokzone.erp.order"].search(
                [("remote_id", "=", values["remote_order_id"]), ("company_id", "=", company.id)], limit=1)
            values["erp_order_id"] = package.id or False
        if record:
            if record.status != values["status"]:
                values["detail_loaded"] = False
            record.write(values)
        else:
            record = self.create(values)
        return record

    def _load_items(self, api_):
        self.ensure_one()
        detail = api_.return_detail(self.remote_id)
        rows = []
        for item in (detail or {}).get("items") or []:
            if isinstance(item, dict):
                rows.append("%s x %s%s%s" % (item.get("quantity") or 0, item.get("product_name") or "-",
                                             " [%s]" % item["sku"] if item.get("sku") else "",
                                             " - %s" % item["reason"] if item.get("reason") else ""))
        self.write({"items_text": "\n".join(rows) or False,
                    "cargo_provider": (detail or {}).get("cargo_provider") or False,
                    "cargo_tracking_no": (detail or {}).get("cargo_tracking_no") or False,
                    "detail_loaded": True})

    def action_open_sale(self):
        self.ensure_one()
        if not self.sale_order_id:
            raise UserError(_("No Odoo sale is linked to this return."))
        return {"type": "ir.actions.act_window", "res_model": "sale.order",
                "res_id": self.sale_order_id.id, "view_mode": "form"}
