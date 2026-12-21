"""Plain data the charger client returns. No Home Assistant imports."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LoginSettings:
    """What the charger's web UI JavaScript gives us to log in with.

    Read at run time from the charger (see webui.py); re-read when a login is
    rejected, because a firmware update can change any of these.
    """

    public_key: str  # base64 OpenSSH "ssh-ed25519" blob, starts AAAAC3NzaC1lZDI1NTE5
    iv: bytes  # exactly 16 bytes, the AES-CBC IV
    username: str | None
    password: str | None


@dataclass(frozen=True, slots=True)
class ChargerStatus:
    """One reading of GET /api/GetChargingStationInfo (data.csInfo).

    Every field is None when the charger omits it or sends something that
    does not parse; a missing field is never an error.
    """

    serial_number: str | None  # chargingStation.serialNumber (falls back to csInfo.id)
    model: str | None  # chargingStation.model
    firmware_version: str | None  # chargingStation.firmwareVersion
    charging_mode: str | None  # csInfo.chargingMode: "ocpp" | "free" | "card"
    connector_status: str | None  # evses[0].connectors[0].cpStatus, e.g. "Charging"
    availability: str | None  # evses[0].connectors[0].availablity (firmware spelling)
    occupied: bool | None  # csInfo.isOccupied (car plugged in)
    current: float | None  # A, connectors[0].current
    voltage: float | None  # V, connectors[0].voltage
    meter_wh: float | None  # lifetime energy, Wh = Meter / 10; None if Meter <= 0 or unparsable

    @property
    def power_w(self) -> float | None:
        """Power in W (single phase: volts x amps), or None if either is unknown.

        No current means no power, even when the voltage is unknown (the charger
        reports no trustworthy voltage while not charging).
        """
        if self.current == 0:
            return 0.0
        if self.current is None or self.voltage is None:
            return None
        return self.current * self.voltage


@dataclass(frozen=True, slots=True)
class NetworkStatus:
    """One reading of GET /api/GetNetworkInfo (data.info)."""

    ocpp_url: str | None  # profile.ocppCsmsUrl, e.g. wss://entry.swtchenergy.com
    ocpp_version: str | None  # profile.ocppVersion, e.g. OCPP16
    security_profile: int | None  # profile.securityProfile
    ocpp_online: bool | None  # profile.isOcppOnline: the charger's link to the Swtch network
    wifi_signal_dbm: float | None = None  # ifaceDetails wlan0 dbm; None if absent or not negative


@dataclass(frozen=True, slots=True)
class CurrentLimit:
    """The connector's current limit, from POST /api/ListComponents.

    amps / attribute_type / writable / variable_name describe the settable
    limit: RealCurrentLimit on the live firmware (or MaxCurrent on firmware
    without it). The charger holds the car's draw to RealCurrentLimit, under
    the DIP-switch ceiling (verified live on v1.3.57.1).
    """

    # The settable limit in A (None if unparsable). Under MIN_CURRENT the charger
    # suspends charging (paused); the integration pauses at PAUSE_CURRENT (1 A).
    amps: float | None
    attribute_type: str | None  # its attrType, echoed back when setting it
    writable: bool  # False when its mutability is "ReadOnly"
    # Its name as the charger lists it (matched case-insensitively); written back as is.
    variable_name: str = "RealCurrentLimit"
    # The charger's MaxCurrent variable. On v1.3.57.1 it reads the hardware
    # ceiling and does NOT follow RealCurrentLimit: not the limit in effect.
    max_current_amps: float | None = None
    hardware_ceiling: float | None = None  # MaxHardCurrent: the DIP-switch ceiling
