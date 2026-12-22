# <img src="custom_components/swtch_switcher/brand/icon.png" width="48" alt="" align="absmiddle"> Swtch-Switcher

Control your Swtch home charger from Home Assistant: see what it's doing, set how
fast it charges, and pause it. It stays on the Swtch network, so your rewards keep
paying.

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=DigitalN&repository=Swtch-Switcher&category=integration)
<!-- ha-marketplace:exclude-end -->

Home Assistant 2026.10 or later · tested on a real charger (Joint Tech EVL007,
firmware v1.3.57.1)

<p>
  <img src="docs/images/device-controls-and-sensors.png" alt="The charger's controls (current limit slider, pause switch), sensors and diagnostics in Home Assistant" width="386" align="top">
  &nbsp;
  <img src="docs/images/device-info.png" alt="Device info card: EVL007 by Joint Tech, firmware v1.3.57.1" width="384" align="top">
</p>

<sub>The charger in Home Assistant, charging at a 6 A limit.</sub>

## What you get

**Controls**

- **Current limit**: how fast it charges, from 6 A up to your charger's ceiling, in
  1 A steps. The ceiling is the most your charger allows, set by a DIP switch inside
  it when it was installed; Swtch-Switcher reads it from the charger.
- **Pause**: stops charging with the car still plugged in. Turn it off and the car
  starts charging again within about a minute. While paused, the current limit sets
  what charging resumes at.

**Readings**

- **Charging status, current, voltage and power**, live.
- **Session energy** since the car was plugged in, and **meter energy**, the
  charger's lifetime total.
- **Plugged in**: whether a car is connected. It hasn't yet been seen to clear when
  you unplug; please [open an issue](https://github.com/DigitalN/Swtch-Switcher/issues)
  if it doesn't.

**Health**, worth an alert

- **Link** and **Link status**: whether Home Assistant can reach the charger.
- **Swtch network**: whether the charger is online to Swtch, which is what keeps
  your rewards paying.
- **Charging mode**: should always read `ocpp`. Anything else means the charger has
  left the Swtch network's control.
- **Wi-Fi signal**: how well the charger hears your Wi-Fi, in dBm. It's off by
  default; to use it, enable it on the charger's device page.

Schedules, time-of-use and solar charging are yours to build in Home Assistant on
top of these.

## Install

1. **Find the charger's IP address.** In your router's list of connected devices it
   usually shows up as Espressif, the maker of its Wi-Fi module. Give it a DHCP
   reservation while you're there, so the address never changes.
2. **Install Swtch-Switcher** with the button at the top of this page, then restart
   Home Assistant when it asks. Or copy `custom_components/swtch_switcher` into your
   `config/custom_components/` folder and restart.
3. **Connect to the charger.**
   [![Open your Home Assistant instance and start setting up Swtch-Switcher.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=swtch_switcher)
   or **Settings → Devices & services → Add integration → Swtch-Switcher**. Enter
   the charger's IP address and **leave the username and password blank**:
   Swtch-Switcher reads the charger's factory login from the charger itself.

**Link status** should read **Connected** within a minute.

## Your Swtch rewards

- **It only changes the current limit.** Everything else is reading, over your home
  network.
- **It never touches the charger's connection to Swtch.** The charger stayed online
  to Swtch through every live test, with the limit set from Home Assistant and with
  charging paused.

## Troubleshooting

- **Link status says Unreachable.** Check the IP address, and that the charger is
  powered and on your network. If its address changed, use **Reconfigure** on the
  integration instead of deleting it.
- **Link status says Login refused or Unexpected answer.** The charger refused the
  login, or answered in a way Swtch-Switcher doesn't recognise. That's what a Swtch
  firmware update looks like. Please
  [open an issue](https://github.com/DigitalN/Swtch-Switcher/issues); the
  [prototype tool](docs/DEVELOPMENT.md#checking-a-charger-with-the-prototype-tool)
  can show what the charger is sending.
- **It disconnects for a moment now and then.** The charger allows one login at a
  time, so opening its web page in a browser logs Swtch-Switcher out. It logs back
  in by itself.

## Credits

The login, request encryption and endpoints were reimplemented from the charger's
own firmware. The read-only
[swtchev-homeassistant](https://github.com/arthvpatel/swtchev-homeassistant)
integration showed that a local API exists; none of its code is used.

Swtch-Switcher isn't affiliated with or endorsed by Swtch or Joint Tech.

## License

Free and open source under the [GNU GPL v3 or later](LICENSE): use it, change it and
share it, but what you share stays open too. To see how it works, build it, or check
a charger on other firmware, see [DEVELOPMENT.md](docs/DEVELOPMENT.md).
