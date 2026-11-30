# Stokzone Connector for Odoo

Connect your Odoo database to [Stokzone](https://stokzone.com) (multi-channel order, stock and price management) in one click.

* Creates a dedicated, least-privilege, password-less API user and an API key that expires (rotated automatically every 60 days).
* Hands the key to Stokzone through a server-to-server handshake; the browser only carries a short-lived one-time code. Nothing is connected until you confirm the Odoo address inside Stokzone.
* Sends HMAC-SHA256 signed change notifications (order confirmed/cancelled, stock, price) that contain only record identifiers.
* Revokes every key and archives the bot user on disconnect or uninstall.

Modules:

* `stokzone_connector` (depends on `sale`): connection, API key and signed order/price notifications.
* `stokzone_connector_stock` (installed automatically when Inventory is installed): stock change notifications.
* `stokzone_connector_website` (installed automatically when eCommerce / `website_sale` is installed): lets the Stokzone bot user keep the eCommerce image gallery in the order set in Stokzone.

Odoo Online (SaaS) does not allow third-party modules; there, connect with an API key from the Stokzone panel.

Branches: one per Odoo version (`17.0`, `18.0`, `19.0`, `20.0`).

License: LGPL-3 (see LICENSE). Support: hello@stokzone.com. Privacy policy: https://stokzone.com/en/privacy
