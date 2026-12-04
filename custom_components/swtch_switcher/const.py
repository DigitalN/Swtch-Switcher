"""Constants for the Swtch-Switcher integration.

No Home Assistant imports here: the charger client modules (api, crypto, webui,
models) and the prototype tool import this file without Home Assistant
installed.
"""

from __future__ import annotations

DOMAIN = "swtch_switcher"
NAME = "Swtch charger"
MANUFACTURER = "Joint Tech"

# Options (config entry options)
CONF_SCAN_INTERVAL = "scan_interval"
# The charger's DIP-switch hardware ceiling, in amps. The current limit can
# move within it but never above it.
CONF_CURRENT_CEILING = "current_ceiling"

DEFAULT_SCAN_INTERVAL = 30  # seconds
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 3600

DEFAULT_CURRENT_CEILING = 32  # A, the DIP-switch setting on the owner's unit
# The lowest current a J1772 charger can offer a car (10 % pilot duty). Below
# this the only meaningful value is 0, which is how pause works.
MIN_CURRENT = 6
# The highest DIP-switch setting the EVL007 has (hardwired model).
HIGHEST_CURRENT_CEILING = 48

DEFAULT_TIMEOUT = 10  # seconds per HTTP request

# The EVL007 has one EVSE with one connector.
EVSE_ID = 1
CONNECTOR_ID = 1

# The connector variable the firmware's "Limit Current (A)" screen writes.
CURRENT_LIMIT_COMPONENT = "ConnectorCtrlr"
CURRENT_LIMIT_VARIABLE = "MaxCurrent"
