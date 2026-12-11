# -*- coding: utf-8 -*-
# Part of Stokzone Connector. License LGPL-3 (see LICENSE file).
"""Minimal client for the Stokzone Web API v1 (https://developers.stokzone.com/api-reference).

Used only when the customer lets Odoo manage orders, stock or prices ("Odoo manages" mode).
The key is a Stokzone Web API key: `sk_live_...` (production) or `sk_test_...` (sandbox);
the host is chosen from the key prefix so a test key can never write to production.
"""
from urllib.parse import quote

import requests

API_URLS = {
    "production": "https://api.stokzone.com/api/v1/web-api/v1",
    "sandbox": "https://sandbox-api.stokzone.com/api/v1/web-api/v1",
}
TIMEOUT = (5, 30)


class StokzoneApiError(Exception):
    def __init__(self, code, detail="", retry_after=0, reason=""):
        super().__init__("%s %s" % (code, detail))
        self.code = code
        self.detail = detail
        self.retry_after = retry_after
        self.reason = reason  # machine-readable code of a structured error ({"code", "message"})


def environment_for(api_key):
    key = (api_key or "").strip()
    if key.startswith("sk_test_"):
        return "sandbox"
    if key.startswith("sk_live_"):
        return "production"
    return None


def _safe(segment):
    segment = str(segment or "")
    if not segment or segment in (".", "..") or "/" in segment or "\\" in segment:
        raise StokzoneApiError("path", "invalid identifier")
    return quote(segment, safe="")


class StokzoneApi:
    def __init__(self, api_key, base_url=None):
        env = environment_for(api_key)
        if not env:
            raise StokzoneApiError("key", "Stokzone Web API key must start with sk_live_ or sk_test_")
        self.api_key = api_key.strip()
        self.base_url = (base_url or API_URLS[env]).rstrip("/")

    def request(self, method, path, ok=(200,), idempotency_key=None, **kwargs):
        headers = {"X-API-Key": self.api_key, "Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key[:64]
        try:
            response = requests.request(method, self.base_url + path, headers=headers,
                                        timeout=TIMEOUT, allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            raise StokzoneApiError("network", type(exc).__name__) from None
        if response.status_code not in ok:
            detail = ""
            try:
                body = response.json()
                detail = body.get("detail") if isinstance(body, dict) else ""
            except ValueError:
                pass
            reason = ""
            if isinstance(detail, dict):
                reason = str(detail.get("code") or "")
                detail = detail.get("message") or ""
            retry = response.headers.get("Retry-After", "")
            raise StokzoneApiError(response.status_code, str(detail or "")[:300],
                                   int(retry) if retry.isdigit() else 0, reason)
        try:
            return response.json()
        except ValueError:
            raise StokzoneApiError("response", "not JSON") from None

    # ------------------------------------------------------------------ orders
    def order_page(self, since, since_id=None, integration_id=None, limit=50):
        params = {"since": since, "limit": limit, "include": "items"}
        if since_id:
            params["since_id"] = since_id
        if integration_id:
            params["integration_id"] = integration_id
        page = self.request("GET", "/orders", params=params)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise StokzoneApiError("response", "orders page")
        return page

    def order(self, order_id):
        return self.request("GET", "/orders/%s" % _safe(order_id))

    def set_external_order_number(self, order_id, number):
        return self.request("PATCH", "/orders/%s" % _safe(order_id),
                            json={"external_order_number": number})

    def create_shipment(self, order_id, values, idempotency_key):
        return self.request("POST", "/orders/%s/shipments" % _safe(order_id), ok=(200, 201),
                            idempotency_key=idempotency_key, json=values)

    def create_invoice(self, order_id, values, idempotency_key):
        return self.request("POST", "/orders/%s/invoices" % _safe(order_id), ok=(200, 201),
                            idempotency_key=idempotency_key, json=values)

    # ------------------------------------------------------------------ stock / price
    def bulk(self, items):
        """PATCH /products/variants/bulk - at most 100 rows, partial success per row."""
        result = self.request("PATCH", "/products/variants/bulk", json={"items": items})
        rows = result.get("results") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise StokzoneApiError("response", "bulk results")
        return {row.get("index"): row for row in rows if isinstance(row, dict)}

    def set_product_value(self, sku, field, value):
        """PATCH /products/{sku}/stock|price for simple (variant-less) products."""
        return self.request("PATCH", "/products/%s/%s" % (_safe(sku), field), json={field: value})

    # ------------------------------------------------------------------ catalog / listings / returns
    def sync_status(self, sku):
        """GET /products/{sku}/sync-status - last stock/price sent per listing and its result.
        Read from Stokzone's own records; no marketplace request is made."""
        return self.request("GET", "/products/%s/sync-status" % _safe(sku))

    def create_product(self, values, idempotency_key=None):
        """POST /products - one card; `options` + `variants` create a variable card (max 100).
        409 = the SKU already exists in Stokzone."""
        return self.request("POST", "/products", ok=(200, 201), idempotency_key=idempotency_key,
                            json=values)

    def return_page(self, offset=0, limit=50):
        page = self.request("GET", "/returns", params={"offset": offset, "limit": limit})
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise StokzoneApiError("response", "returns page")
        return page

    def return_detail(self, return_id):
        return self.request("GET", "/returns/%s" % _safe(return_id))
