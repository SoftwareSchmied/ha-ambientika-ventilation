<h1 align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/banner-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/banner-light.png">
  <img src="docs/images/banner-light.png" width="100%" alt="Ambientika Integration. Six highlights: cloud and local data; commands confirmed in about 6 seconds; about 100 derived values; schedules as an editable calendar; read-back checks, safe retries and repair issues; 25 languages.">
</picture>
</h1>

<p align="center">
  <strong>Your Südwind Ambientika ventilation units in Home Assistant: cloud and local, commands confirmed in about 6 seconds, schedules as a calendar and around 100 derived values.</strong>
</p>

<p align="center">
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/releases"><img src="https://img.shields.io/github/v/release/SoftwareSchmied/ha-ambientika-ventilation?include_prereleases&label=version" alt="Latest version"></a>
  <a href="https://github.com/hacs/default/pull/10223"><img src="https://img.shields.io/badge/HACS-default-41BDF5" alt="Available in the default HACS catalog"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2026.9%2B-18BCF2" alt="Home Assistant 2026.9 or newer">
  <img src="https://img.shields.io/badge/languages-25-success" alt="25 languages">
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/ci.yml"><img src="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/codeql.yml"><img src="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT License"></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=SoftwareSchmied&amp;repository=ha-ambientika-ventilation&amp;category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open this repository in HACS"></a>
</p>

<p align="center">
  <a href="#quick-install"><b>Install</b></a> ·
  <a href="#what-you-get">Features</a> ·
  <a href="#supported-devices">Supported devices</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/issues">Issues</a>
</p>

<!-- Gallery: add real dashboard screenshots here once they exist (docs/images/gallery-light.png and gallery-dark.png, with a picture element like the banner above). -->

> [!NOTE]
> **Version 1.0** adds local data, about 100 derived values, schedules as a calendar, a climate entity, NeuraCell-X protection, 25 languages and a robustness overhaul of the cloud connection. An update from 0.9.x keeps existing entity IDs, history and automations; see [Updating](docs/INSTALL.md#updating) and the [changelog](CHANGELOG.md). I tested it on Home Assistant 2026.12 with two Ghost masters. Feedback is very welcome.

> [!NOTE]
> Ambientika Integration was named Ambientika Ventilation up to version 1.0.0-beta.1. The domain `ambientika_ventilation`, entity IDs and settings are unchanged.

## Quick install

**1. Install** it from HACS: search for **Ambientika Integration** or press the button above, then restart Home Assistant (2026.9.0 or newer).

**2. Add it:** Settings → Devices & services → Add integration → **Ambientika Integration**.

[![Add the integration to your Home Assistant.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ambientika_ventilation)

**3. Sign in** with the email address and password of your Ambientika app. Units, zones and houses appear on their own, no YAML.

> [!TIP]
> **For local data, Home Assistant must be in the same network (VLAN) as the units.** The units announce their state by broadcast, and routers never forward broadcasts. On Home Assistant OS one command (`ha network vlan ...`) adds an interface in the units' VLAN, see [Local data](docs/LOCAL_DATA.md). Without it, everything still works through the cloud.

Manual install, migration from the former integration and removal: [docs/INSTALL.md](docs/INSTALL.md).

## What you get

| Feature | What it does |
|---|---|
| **Cloud plus local** | The units broadcast their physical state every 27 seconds and on every change. The integration listens passively and sends nothing. Effective values prefer fresh local data and fall back to the cloud. |
| **Real airflow direction** | The physical direction and the real fan stage, not just what was requested. |
| **Commands you can trust** | Every write sends a complete, validated state and is read back. Local data confirms a command in about 6 seconds. |
| **About 100 derived values** | Runtimes, airflow and air volume, estimated power and energy, heat recovery, dew point, filter forecast, zone and house totals. |
| **Honest room climate** | Averaged temperature and humidity from valid readings only, with a plausibility filter against outliers. |
| **Schedules as a calendar** | Weekly time slots as an editable Home Assistant calendar, with a safe "copy day". |
| **Real controls** | Climate card, fan, selects, Night preset, Turbo when available and the `set_state` action for atomic changes. Rename house, zone and device from Home Assistant. |
| **NeuraCell-X protection** | Optional radon and dew-point protection that drives your units from your own sensors. |
| **Privacy first** | Masked serials, no addresses in attributes, diagnostics without secrets. |
| **25 languages** | English and German are maintained by the project; the other languages have not yet been reviewed by native speakers, corrections welcome. |

### What only this integration offers

| Capability | In practice |
|---|---|
| Local data | Direction, real fan stage and local connection straight from the units, with the cloud as fallback |
| Command confirmation in about 6 seconds | Local feedback confirms a command long before the next cloud refresh |
| About 100 derived values | Energy, airflow, dew point, filter forecast and more, all checkable in the entity list |
| Schedules as an editable calendar | Create, edit and delete weekly slots in the calendar card, with copy day |
| Zone and house totals | Airflow, energy and climate summed over a zone or the whole house |
| Verified writes | Complete validated state, read-back and safe retries, so nothing is sent twice by mistake |
| Repair issues and diagnostics | Problems show up as repair issues; diagnostics keep passwords, tokens and names out |

## Supported devices

| Family | Discovery | Monitoring | Control | Status |
|---|:---:|:---:|:---:|---|
| Ghost | Yes | Yes | Yes | Validated on two installations |
| Diamond | Yes | Yes | Yes | Field reports welcome |
| Icon | Yes | Yes | Yes | Field reports welcome |
| Gemini | Yes | Yes | Yes | Field reports welcome |

Non-Gemini installations are controlled through the master of each ventilation zone. Slave units expose their own sensor values and stay read-only. Their only control is an optional filter maintenance record (Configure, off by default): pressing the slave's reset button records the maintenance and never resets the zone master, a deliberate difference from the vendor integration. Details: [docs/CONTROLS.md](docs/CONTROLS.md).

## Tested, and what is not yet

| Area | State |
|---|---|
| Ghost masters, cloud and local data | Tested on hardware |
| Schedule writes (calendar and actions) | Not yet verified against a unit with an active schedule |
| Rename of a device, a zone and a house | Tested on hardware |
| Slave units (including the filter maintenance record) and Turbo writes | Not yet tested on hardware |
| NeuraCell-X radon and dew-point protection | Not yet tested on hardware. It needs a radon sensor or NeuraCell-X hardware and is a convenience, never your only radon or moisture safeguard |

Please report unexpected behaviour with the diagnostics download.

## Highlights

**Local data.** The integration listens passively on UDP port 45000 plus the zone index and adds physical direction, physical fan stage, zone coupling, running state, a local connection sensor and a data-source diagnostic (`local_udp`, `cloud`, `degraded`, `offline`). If the cloud is down, local values keep the state current. Reception is Automatic (default), On or Off under Configure. Docker needs `network_mode: host`; Home Assistant OS and Supervised work as they are. Details: [docs/LOCAL_DATA.md](docs/LOCAL_DATA.md).

**Schedules without the app.** Every weekly time slot shows up as a recurring event in the house time zone. Create, edit or delete it in the calendar card, or use the actions `set_time_slot`, `delete_time_slot`, `clear_schedule`, `get_schedule` and `copy_schedule_day`. The copy action checks everything first and restores the target days if a request fails. More in [docs/SCHEDULES.md](docs/SCHEDULES.md).

**Writes that fail safely.** If a unit is offline, scheduled, blocked by its filter state or does not support the mode, the write fails early with a clear message instead of half applying.

**NeuraCell-X protection (optional).** Off by default and creates nothing until you pick a source. Above your radon threshold every controllable unit runs Intake and gets its previous state back afterwards. For dew point, units are switched off while outdoor air would bring moisture in. Radon protection always has priority. Details: [docs/NEURACELL_X.md](docs/NEURACELL_X.md).

## Documentation

<table>
  <tr><td><a href="docs/INSTALL.md">Install</a> – migration, removal</td><td><a href="docs/LOCAL_DATA.md">Local data</a> – network, VLAN, options</td></tr>
  <tr><td><a href="docs/SCHEDULES.md">Schedules</a> – calendar, rename actions</td><td><a href="docs/DERIVED_DATA.md">Derived values</a> – and their options</td></tr>
  <tr><td><a href="docs/NEURACELL_X.md">NeuraCell-X</a> – radon and dew point</td><td><a href="docs/RELIABILITY.md">Reliability</a> – cloud usage, retries</td></tr>
  <tr><td><a href="docs/CONTROLS.md">Controls</a> – locks, filter reset</td><td><a href="docs/TROUBLESHOOTING.md">Troubleshooting</a> – diagnostics, privacy</td></tr>
  <tr><td><a href="docs/ENTITIES.md">All entities</a></td><td><a href="docs/API_REFERENCE.md">API resources</a> and <a href="docs/ARCHITECTURE.md">architecture</a></td></tr>
  <tr><td><a href="docs/PROVENANCE.md">Provenance</a> – protocol and assets</td><td><a href="docs/CORE_READINESS.md">Core readiness</a> and <a href="docs/RELEASE.md">release process</a></td></tr>
</table>

<details>
<summary><b>Requirements</b></summary>

- Home Assistant 2026.9.0 or newer. Every change is tested in CI with the pinned stack (2026.12.3) and with the minimum stack (2026.9.4); live it runs on 2026.12.3
- An Ambientika cloud account with at least one configured unit
- Internet access from Home Assistant to `app.ambientika.eu` on TCP port 4521
- For local data (optional, recommended): Home Assistant in the same network or VLAN as the units

The integration uses the same email address and password as the Ambientika mobile app. Credentials and tokens stay in the Home Assistant config entry and never appear in logs or diagnostics. Optionally the password is not stored at all: only the 180-day token is kept and renewed automatically.

</details>

<details>
<summary><b>Languages</b></summary>

English (en), German (de), Italian (it), French (fr), Spanish (es), Catalan (ca), Portuguese (pt), Romanian (ro), Dutch (nl), Swedish (sv), Danish (da), Norwegian Bokmal (nb), Finnish (fi), Estonian (et), Polish (pl), Czech (cs), Slovak (sk), Slovenian (sl), Croatian (hr), Ukrainian (uk), Hungarian (hu), Lithuanian (lt), Latvian (lv), Greek (el) and Bulgarian (bg).

English and German are maintained by the project; the other languages have not yet been reviewed by native speakers. Corrections are welcome through issues or pull requests.

</details>

<details>
<summary><b>Default entities per unit</b></summary>

| Platform | Entities |
|---|---|
| Climate | One card per unit: off / fan only, operating modes, fan speed, humidity target |
| Fan, preset | Ventilation power and speed, Night |
| Select | Operating mode, humidity target, twilight sensor (when supported) |
| Sensor | Temperature, humidity, air quality, filter status, fan speed |
| Binary sensor | Humidity alarm, filter attention, night detected, schedule active, cloud connection, local connection |
| Switch, button, calendar | Schedule control, reset filter status, weekly schedule |

Diagnostic and detail entities are disabled by default. The full catalog is in [docs/ENTITIES.md](docs/ENTITIES.md).

</details>

<details>
<summary><b>Privacy and diagnostics</b></summary>

Download diagnostics under Settings → Devices & services → Ambientika → ⋮ → Download diagnostics. They contain versions, capabilities, counters, failure causes and the token expiry date. Passwords, tokens, email addresses, house and room names, full serial numbers, exact payloads and callback URLs are excluded. Serials are masked and addresses are never entity attributes.

</details>

<details>
<summary><b>Automation ideas</b></summary>

- Raise ventilation when bathroom humidity rises.
- Switch to Night as part of a bedtime scene.
- Notify when the filter needs attention.
- Switch off a weekly schedule before applying a temporary manual mode.

Use Home Assistant's entity picker when creating automations so that stable entity registry IDs are used. Write actions fail safely when a device is offline, scheduled, blocked by its filter state, or does not support the chosen mode.

</details>

## Help and feedback

- **Bugs and questions:** open an [issue](https://github.com/SoftwareSchmied/ha-ambientika-ventilation/issues) and attach the diagnostics download.
- **Your hardware:** field reports for Diamond, Icon and Gemini, slaves and NeuraCell-X are especially welcome.

A star on GitHub helps other owners find the integration.

## Contributing

Code, translations and field reports are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## License and trademarks

MIT License. This is an independent community project, not affiliated with or endorsed by Südwind s.r.l. Ambientika and Südwind are trademarks of their respective owner and are used only to describe compatibility.
