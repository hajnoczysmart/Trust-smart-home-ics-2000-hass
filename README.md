# Trust Smart Home (ICS-2000) – Home Assistant integration

Control the devices, groups and scenes you added in the Trust Smart Home app (via the
ICS-2000 hub) from Home Assistant. Supports 433 MHz KlikAanKlikUit/Trust, Zigbee,
Somfy RTS and Brel devices, the 868 MHz security system devices, the ICS-2000 alarm system and the P1 energy meter. No
external Python packages are required.

The device types, status positions and command values come from the official
Trust Smart Home Android app (`com.trust.smarthome.commons.models.devices`).
The cloud communication and the command frame are based on
[ics_2000_python](https://github.com/zefanjajobse/ics_2000_python) (Apache-2.0) and are
byte-identical to it.

## Installation

1. HACS → ⋮ (top right) → Custom repositories →
   `https://github.com/hajnoczysmart/Trust-smart-home-ics-2000-hass`, type: *Integration*.
2. Find *Trust Smart Home (ICS-2000)* in HACS → Download → restart Home Assistant.
3. Settings → Devices & services → Add integration → *Trust Smart Home*.
4. Enter the e-mail address and password of your Trust Smart Home app account. The hub is
   found on your local network automatically (like the app finds it, by its MAC address from
   your account), and commands are then sent over the LAN (UDP 2012), falling back to the
   cloud automatically. Enter the hub's IP address only if it is not found (for example when
   Home Assistant runs in a container without host networking).

**Upgrading from v0.x:** the settings are compatible, but the entity IDs changed. The
cleanest way is to delete the old integration entry and add it again.

## Supported devices

| Device | Home Assistant entity |
|---|---|
| 433 MHz switch, plug | `switch` |
| 433 MHz dimmer, bulb, rotary dimmer | `light`, brightness in 15 steps |
| Zigbee switch, plug, built-in switch | `switch` |
| Zigbee dimmer, built-in dimmer, plug dimmer | `light`, brightness |
| Zigbee bulb: RGB, tunable white, generic | `light`: brightness, colour (HS), colour temperature, effects (colour loop, disco, police) – whatever the bulb advertises |
| Zigbee light group | `light` for the group with the members' features (colour, colour temperature, effects); its state is derived from the members (on if any member is on) |
| 433 MHz motor/actuator | `cover`: open / close / stop |
| 433 MHz actuator with slider | `cover`: open / close / position |
| Somfy RTS, Brel | `cover`: open / close / stop ("my") |
| 433 MHz motion and contact sensor, dusk sensor | `binary_sensor` |
| 433 MHz doorbell button | `binary_sensor` (pressed), `button` to ring the paired chime |
| 433 MHz chime | `button` (ring) |
| 433 MHz remotes and wall switches | per channel: `binary_sensor` (last button pressed), `event` on button press, `button` to transmit as the remote |
| Security system remote, 868 MHz | `event` (arm / disarm), low battery |
| Security system devices, 868 MHz: contact, motion, smoke, siren | `binary_sensor` + tamper, low battery, connectivity; siren: *Test signal* button, *Sound alarm* and *Panic alarm* buttons (both disabled by default) |
| Zigbee sensors: multi-purpose, leakage, smoke, CO, FireAngel, temperature/humidity | `binary_sensor` (alarm according to the zone type, tamper, occupancy) and `sensor` (temperature, humidity, battery) |
| ICS-2000 alarm system | `alarm_control_panel`: arm, disarm, state (arming / armed / triggered), trigger = panic; *Panic* button and *Panic mode* switch on the same device; attributes `walkout_remaining` (countdown while arming; the app's walkout is a fixed 85 s), `cloud_stale` and `open_contacts` (open security contact sensors, which make arming fail); arming after an arm error or a disarm by the remote sends disarm first, then arm once the hub reports disarmed; like the app, the alarm shows *arming* (or *disarmed*, which also stops the countdown) as soon as the command is given, until the hub reports the change (at most 60 s); optional alarm code for arming and disarming (*Alarm settings* in the options menu, empty = no code; trigger/panic never asks for it; leave the entity's own *Default code* empty, or Home Assistant never asks) |
| P1 energy module | `sensor`: current consumption/production (W), energy consumed/produced (kWh, low/high tariff), gas and water (m³), tariff |
| Scenes from the app | `scene` (activate) |
| Rules (automations) from the app | `switch` to enable/disable, `button` to run now; on a shared *Rules* device |
| ICS-2000 hub | on the hub device: *Hub LED* and *Automatic firmware updates* switches, *Restart hub* button, firmware / Zigbee firmware / Zigbee channel sensors, *Local communication only* |

Zigbee devices that report themselves offline are shown as unavailable. Mains-powered Zigbee devices (bulbs, plugs, built-in
switches and dimmers) have an *Identify* button: the device blinks for about 3 seconds,
which shows the hub can reach it. Battery-powered Zigbee devices (sensors, lock, remote)
sleep most of the time and ignore it, so they have no such button.

## Testing alarms and the doorbell

Dashboard button for panic (replace `button.security_panic` with the *Panic* entity of your alarm):

```yaml
type: button
name: Panic
icon: mdi:alarm-light
tap_action:
  action: perform-action
  perform_action: button.press
  target:
    entity_id: button.security_panic
confirmation:
  text: Sound the panic alarm?
```

- **Doorbell button:** *Ring* makes the hub send the button's code, so the paired chime rings.
- **Security siren (868 MHz):** *Test signal* sends the short "arm error" signal. *Sound alarm* triggers
  the real alarm; the app has no command to stop it, so the siren sounds for its configured
  duration. It is disabled by default (enable it in the entity settings if you need it).
- **Panic alarm (868 MHz siren):** the alarm panel's *Trigger* button (Home Assistant's alarm card shows it)
  sets the siren to panic, the same command as the app's panic button. The *Panic* button on the alarm
  device does the same and is enabled by default; the *Panic alarm* button on the siren is disabled by default.
  The *Panic mode* switch turns panic on (siren value 21). Off sends the app's calm: disarm to the alarm module, five times. The switch shows the last command, because the hub's status does not show panic going back off.
  The Home Assistant arm/disarm dialog shows only the arm modes, so use the *Panic* button or switch on the
  device page, or a dashboard button (see below). It is disabled by default, so an accidental press cannot sound the siren.
  Home Assistant has no command to stop it; whether disarming the alarm stops it is not verified.
  This has not been tested on a real siren yet; please report what happens.
- **Smoke detectors:** use the test button on the detector itself (the app cannot trigger a
  test either). The detector sounds, and within a few seconds its *Smoke* sensor in Home
  Assistant turns on, which tests the whole chain.

The cloud often keeps returning the old value for a while after a command (especially
for groups and their members). The integration therefore only takes over a value from the
cloud when it actually changes: a stale, unchanged value never overwrites what you just
set, while changes made elsewhere (for example in the app) still show up.

Every device also has a *Raw status* diagnostic sensor showing its full status list. It is
enabled by default only for devices without dedicated support (lock, Zigbee Light Link
remote, Forest, Motion Blinds).

## Remotes and wall switches

For each channel the hub stores which button was pressed last (on = 1, off = 0).
This gives three things:

- **"Channel N" binary sensor:** on if the "on" button was pressed last.
- **"Button press" event:** event type `channel_<N>_on` or `channel_<N>_off`. In automations,
  use an *Event entity* trigger, or watch the state change of its `event_type` attribute.
- **Device triggers:** in the automation editor choose *Device* → the remote → e.g.
  *"Channel 2" ON pressed*.
- **"Channel N on/off" buttons:** the hub transmits as the remote, so 433 MHz devices that
  were paired directly with the remote can be switched too. For the 16-channel remote these
  are disabled by default (enable them in the entity settings).

**Limitation:** the hub does not push updates; the integration polls (every 3 seconds by default). Pressing
the same button twice, or on and off quickly on the same channel, cannot be seen, and an
event may arrive up to one polling interval late. Changes caused by the integration's own buttons are
not reported as button presses.

## Rules from the app

Rules (automations) created in the Trust Smart Home app appear on a *Rules* device:

- a **switch** per rule enables or disables it, like the toggle in the app;
- a **Run** button executes the rule's actions immediately.

Internal rules of the security system are hidden, as in the app.

## Hub LED

The *ICS-2000 → Hub LED* switch turns the hub's LED on or off, like the switch in the
app's settings. When the hub is reachable on the LAN, the integration reads the current
setting from the hub; otherwise the change is sent through the cloud and the last value set
from Home Assistant is shown.

## The hub itself

These come from the hub on the LAN (the same requests the app's settings screen uses) and
are read at start-up and every 6 hours:

- **Restart hub** button: like *Reboot* in the app's settings, e.g. for an automation when
  the hub has lost its cloud connection.
- **Automatic firmware updates** switch: the app's setting; turn it off to keep a firmware
  version that works for you.
- **Firmware version**, **Zigbee firmware version**, **Zigbee channel** (diagnostic sensors;
  the firmware version is also shown on the hub device).
- **Local communication only**: the app's "force local communication" setting (read only).

Without a connection to the hub on the LAN these show no value.

## Transitions (fades)

Dimmable lights support Home Assistant's *transition*: for example
`light.turn_on` with `brightness_pct: 100` and `transition: 1800` makes a 30-minute wake-up
light, and `light.turn_off` with `transition: 600` dims out over 10 minutes. The bulbs have
no fade of their own, so the integration steps the brightness (at most two steps a second on
the LAN, one every 3 seconds through the cloud). After a fade-out, the next plain *turn on*
returns to the brightness from before the fade. Any other command stops a running fade.

## Estimated power and energy

The hub does not measure consumption, but you can enter how much a light or plug draws and
let Home Assistant estimate it: Configure → *Estimated power of lights and plugs* → pick the
device → enter its power in watts (for a light: at full brightness; for a plug: the device
plugged into it). Enter 0 to remove it again.

Each such device gets two sensors:

- **Estimated power** (W): the entered power while the device is on, 0 while it is off.
  For dimmable lights it follows the brightness when *Scale with brightness* is on (the
  default), e.g. a 9 W bulb at 50 % shows 4.5 W.
- **Estimated energy** (kWh): the power summed over time. It can be added to the Energy
  dashboard (*Individual devices*), and it continues after a restart.

These are estimates based on the on/off state and the value you entered, not measurements.
LED bulbs do not use power exactly in proportion to their brightness, and a plug's
consumption depends on what is plugged in. If Home Assistant or the cloud is unavailable
for a while, at most 2 minutes of that gap is counted.

## Security system on the LAN

When the hub's address is known, the alarm module, the 868 MHz security devices (contact,
motion and smoke sensors, siren, remote) and the Zigbee safety sensors (smoke, CO, leakage,
FireAngel) are read from the hub every second, in a loop of
their own that does not wait for the cloud. Measured on a real hub: the cloud took 6 s
(median, up to 19 s) per status request, the hub answered each security device in about
90 ms with the same values. Lights and other devices are read in the same loop (below). Each device's first
answer must match the cloud's; a device that does not match stays on the cloud. When the
hub does not answer at all three rounds in a row, the cloud takes over for a minute; a hub
that answers *busy* (for example while it arms the sensors by radio at the end of the walkout)
is simply asked again the next second. The alarm module is read first in each round. Commands go first: the loop pauses while a command is sent and for 2 s after it, and a command waits up to about 3 s for a busy hub before it goes through the cloud. The
diagnostics file shows which devices are read on the LAN (`security_lan`).

## Lights and other devices on the LAN

The app itself always reads states from the Trust cloud. When the hub's address is known,
the integration also reads lights, switches and Zigbee sensors from the hub, in the LAN loop
of the security system (see above); there is no option for it any more (it was an
experimental setting before 1.18). Measured on one hub with 433 MHz switches, Zigbee
dimmers, Zigbee RGB lights and Zigbee smoke/CO sensors; other device types are checked
against the cloud first and stay on the cloud when their answer does not match:

- **Read from the hub:** lights, switches/plugs and Zigbee sensors. Each second the alarm
  module and the sensors that trigger it are read, then 3 of the rest (siren, remote, lights)
  in turn (with 16 lights each one about every 6 s; the hub answers only about 10 requests
  a second, and a fully busy hub delays commands),
  without waiting for the cloud, which took 6-28 s per request on a real hub. Their states
  are fresher (the cloud often reports an old value for a while after a command), and they
  keep working when the Trust cloud is unavailable. Groups follow their members. A value read on
  the hub also corrects what Home Assistant shows (for example the colour mode). After a
  command, the commanded value stays shown until the hub reports it (at most 15 s): the hub
  applies queued commands one by one and reports older values meanwhile (measured up to 6 s
  while a slider is moved). The colour (pointer and its values) is checked as one. Values the
  cloud reports for these devices are ignored (it often reports old ones). The diagnostics
  file lists the latest changes of shown values and where they came from (`recent_changes`).
- **Always from the cloud:** covers (Somfy and other motors), the P1 energy module and
  rules. The hub does not keep their states (it answers with zeros, or not at all).
- **Checked first:** a device is only read from the hub after its first answer matches the
  cloud's (for example not all zeros where the cloud has a value). Devices that fail the check
  stay on the cloud.
- **Busy or unreachable hub:** a busy hub is asked again the next second; when it does not
  answer at all three rounds in a row, the cloud takes over for a minute. Devices that are not
  refreshed keep their last value for 5 minutes before they are shown as unavailable.

Each device takes about 0.1 s (the hub answers one request at a time; the integration
acknowledges each answer like the app, otherwise the hub would pause for a second).
Commands always have priority: the loop pauses while a command is sent and for 2 s after it.

The diagnostics file shows which devices are read from the hub (`security_lan`),
the hub's raw answers and their timing (`local_status_probe`), and an acknowledgement test
(`local_status_ack_test`, a few seconds).

## P1 energy module

The hub uploads fresh P1 values to the cloud only for a few minutes after the app's energy
screen asked for them (issue #3): the app calls `entity.php?action=check` for the P1 module
every 10 s while that screen is open, and without it the cloud keeps returning the last
uploaded values, which can be hours old. The integration makes the same request every 30 s
and takes the P1 values from its answer. The P1 sensors carry `status_version` (it goes up
with every upload), `status_version_changed` and `last_check`: when `status_version` stops
moving, the values are stale rather than unchanged. After three failed requests in a row the
integration falls back to the ordinary status request.

## Light colours

Zigbee colour lights keep several colour values at once (hue/saturation, xy, colour
temperature); the *colour pointer* tells which one is current, and the integration reads
it the way the app does: 8 hue/saturation, 5 xy, 9 colour temperature, anything else warm
white. Measured on a real hub: after a colour temperature command, RGB lights report the
mired value in the xy slot (index 5) with pointer 5; this is shown as colour temperature.
A group takes its whole colour from the member that changed last, and only members that
are on change the group's brightness and colour: members that are off or unpowered report
0 for both (measured).

## Light effects

Zigbee colour bulbs that support it (and groups containing such bulbs) offer the app's two
effects in Home Assistant's effect list: *colorloop* (slowly cycles through the colours,
30 s per loop) and *disco*. Choose *off* to stop the effect. These are the same commands
the app uses in rules; they have not been tried on every bulb yet.

*police* flashes red and blue, once a second. It is done by Home Assistant (one colour
command per light per second), so it is only offered when the hub is reachable on the LAN. On a group the members flash alternately. Any other command ends it; choosing
*off* also restores the previous colour.

## Settings

Configure → *Settings*: the status polling interval (1–60 seconds, default 3). Lower values
make state changes and button-press events show up faster, at the cost of more requests to
the Trust cloud.

## Diagnostics

Settings → Devices & services → Trust Smart Home → ⋮ → *Download diagnostics* gives a file
with the device list, device types and current status values, useful for reporting
problems or new device types. E-mail, password, hub key, MAC, home ID and hub address are
removed.

## Extra sensor for any device

Configure → *Extra sensor for a device* → pick a device → expose one position of its raw status list as a binary or
numeric sensor. Trigger the device, reopen the dialog, and you will see which number changed.

## Not supported

- **Lock, Zigbee Light Link remote, Forest and Motion Blinds:** how to control them cannot
  be determined reliably from the app, so only their raw status is shown (they can be
  exposed with the extra sensor feature).
- **XY colour mode:** the colour of Zigbee bulbs that only advertise XY colour cannot be set
  (brightness and white can). The app's own bulbs also advertise HS.
- **Alarm "home" mode:** the ICS-2000 alarm has a single armed state, shown in Home Assistant
  as "armed away".
- **Alarm countdown:** the hub reports the walkout state but not how long it lasts, as far as
  known. While arming, `walkout_remaining` counts down from the 85-second walkout time set in the app, and the
  countdown starts when Home Assistant first sees the walkout, so with a long scan interval it
  starts late. The alarm stays available through a failed cloud poll and `cloud_stale` shows
  when its state may be older than the last poll.
- **Wi-Fi cameras and Wi-Fi devices:** they do not use the ICS-2000 protocol.
- **New devices:** the device list is read at startup. After adding a device in the app,
  reload the integration.

## Testing

Tested with Home Assistant on a real ICS-2000 hub. Not every device type listed above has
been tried on hardware yet; reports for other devices are welcome.

In addition, automated checks verify that:

- the command frame and encryption are byte-identical to the working `ics_2000_python`
  library in 200 random cases;
- the device catalogue returns the app's values for every device family;
- every Home Assistant name and method used exists in the Home Assistant 2026.11 source;
- the platform logic (which commands are sent, how state is read, when button presses and
  group states are reported) runs against stubbed Home Assistant classes.

If something does not work, enable debug logging and include the relevant lines in an issue:

```yaml
logger:
  logs:
    custom_components.trust_smart_home: debug
```

The user interface is in English.

## Security

- **Credentials:** the Trust cloud API needs your e-mail and password with every request, so
  they are stored in Home Assistant's config entry (like other cloud integrations). They are
  only sent to `https://trustsmartcloud2.com` over HTTPS with certificate verification.
  Error messages and logs are scrubbed, so the password, e-mail, hub MAC and commands never
  appear in them. Consider using a strong, unique password for your Trust account.
- **Local control:** commands to the hub on your LAN (UDP 2012) are encrypted with your
  home's AES key, exactly like the app does. The hub address is validated (IP address or
  host name only).
- **Data from the cloud** (hub key and MAC, device lists, status values) is validated before
  use; malformed entries are skipped instead of breaking the integration.
- No other services are contacted, and no external Python packages are installed.

## License and credits

Licensed under the [Apache License 2.0](LICENSE).

The communication part of `api.py` is based on
[ics_2000_python](https://github.com/zefanjajobse/ics_2000_python) (Apache License 2.0);
the rest is original code.
