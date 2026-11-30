# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def uninstall_hook(env):
    """Uninstall cleanly: tell Stokzone (best effort), revoke every Stokzone API key, archive
    the bot user and delete the module's settings. Runs before the module's tables are dropped."""
    try:
        env["stokzone.connector"].sudo()._disconnect(notify=True, reason="uninstall")
    except Exception:  # noqa: BLE001 - uninstall must never be blocked
        _logger.exception("Stokzone Connector: clean-up during uninstall failed")
    # Leave no settings behind (addresses, consent, ids).
    env["ir.config_parameter"].sudo().search([("key", "=like", "stokzone_connector.%")]).unlink()
