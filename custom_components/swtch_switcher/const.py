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

DEFAULT_SCAN_INTERVAL = 30  # seconds
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 3600

# The current limit moves within the charger's DIP-switch hardware ceiling,
# which the integration reads from the charger (MaxHardCurrent); this is the
# fallback when a charger does not report it.
DEFAULT_CURRENT_CEILING = 32  # A
# The lowest current a J1772 charger can offer a car (10 % pilot duty), and
# the lowest at which the owner's charger still charges (proven live).
MIN_CURRENT = 6
# The limit that pauses: any setting from 1 to 5 A makes the charger suspend
# itself (SuspendedEVSE, contactors open, session still open) and a setting of
# MIN_CURRENT or more resumes it. The charger rejects 0. Proven live 2026-12-04.
PAUSE_CURRENT = 1
# The highest DIP-switch setting the EVL007 has (hardwired model).
HIGHEST_CURRENT_CEILING = 48

DEFAULT_TIMEOUT = 10  # seconds per HTTP request

# The EVL007 has one EVSE with one connector.
EVSE_ID = 1
CONNECTOR_ID = 1

# The component that holds the connector's current-limit variables (see api.py).
CURRENT_LIMIT_COMPONENT = "ConnectorCtrlr"
