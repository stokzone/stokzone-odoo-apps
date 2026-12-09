-- Neutralized (staging / test copy) databases never write to the live Stokzone account.
DELETE FROM ir_config_parameter WHERE key = 'stokzone_connector.erp_bound_db';
