"""Constants for the Synology Manager integration."""

DOMAIN = "synology_manager"

# The core Synology DSM integration whose connection this integration reuses.
SYNOLOGY_DSM_DOMAIN = "synology_dsm"

CONF_DSM_ENTRY_ID = "dsm_entry_id"
CONF_NAME_PREFIX = "name_prefix"

# Keys of version 1 entries (own credentials), read only by the migration.
CONF_HOST = "host"
CONF_PORT = "port"

DEFAULT_NAME_PREFIX = "Synology"
DEFAULT_SCAN_INTERVAL_HOURS = 6
