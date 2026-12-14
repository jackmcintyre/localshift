# LocalShift

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)

LocalShift is a Home Assistant custom integration that runs a Tesla Powerwall
against wholesale electricity prices. Every few minutes it plans the next 24
hours of charging and discharging from Amber Electric prices, Solcast solar
forecasts and your household's own load history, then drives the Powerwall to
follow that plan.

It is for households that have:

- a **Tesla Powerwall** controlled through the
  [Teslemetry](https://www.home-assistant.io/integrations/teslemetry/)
  integration,
- an **Amber Electric** plan (wholesale spot pricing, so Australia), read
  through the core [Amber Electric](https://www.home-assistant.io/integrations/amber/)
  integration or the Amber Express custom integration,
- **rooftop solar** with a [Solcast](https://github.com/BJReplay/ha-solcast-solar)
  forecast.

If any of those is missing, LocalShift will not do anything useful for you yet.

> LocalShift sends commands to a real battery. Turn on
> `switch.localshift_dry_run` straight after setup: it logs every decision
> without sending a command, so you can watch a few days of plans before you
> let it act.

## What it does

- Charges from the grid when prices are cheap and the battery will need it
  before the evening peak (the "demand window").
- Holds the battery through the demand window so the house runs on stored
  energy rather than peak-priced imports.
- Holds back when the solar forecast will fill the battery anyway, and
  optionally exports during a genuine price spike (off by default).
- Refuses to cycle the battery for a thin margin, which protects battery life.
- Steps aside when Tesla takes control (Storm Watch, grid events, VPP), and
  respects manual mode changes.
- Explains itself: every mode change is logged with its reason, and the
  bundled dashboard shows the plan, the decisions and the money.

The plan comes from a dynamic-programming optimizer rather than a set of
threshold rules. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
[docs/PLANNING_MODEL.md](docs/PLANNING_MODEL.md) explain how it works.

## Install

LocalShift is not yet in the HACS default list, so add it as a custom
repository.

### HACS (custom repository)

1. Install the prerequisites above (Teslemetry, Amber Electric or Amber
   Express, Solcast) and check their entities are updating.
2. In Home Assistant, open **HACS**, then the three-dots menu, then
   **Custom repositories**.
3. Add `https://github.com/jackmcintyre/localshift` with type **Integration**.
4. Search HACS for **LocalShift**, download the latest release, and restart
   Home Assistant.

Releases are published as tagged GitHub releases, starting at v0.1.0. HACS
shows an update when a new release is out; download it and restart Home
Assistant to apply it.

### Manual

Download the latest release from the
[releases page](https://github.com/jackmcintyre/localshift/releases), copy its
`custom_components/localshift/` into the `custom_components/` folder of your
Home Assistant configuration, then restart Home Assistant. Repeat for each
new release.

## Configure

1. Go to **Settings > Devices & services > Add integration** and choose
   **LocalShift**.
2. The setup flow asks for, in order:
   - your Teslemetry Powerwall entities (operation mode, backup reserve, state
     of charge, and grid, battery, solar and load power);
   - your pricing source (Amber or Amber Express) and its price entities;
   - your Solcast forecast entities and a notify service (required; it must
     be a `notify.*` service).

   Defaults are pre-filled from the standard entity names of those
   integrations; change any that differ in your install.
3. Turn on `switch.localshift_dry_run` and watch the plan for a few days.
4. Use **Configure** on the integration to change entity mappings, the demand
   window, notifications and the optimization mode (`self_consumption`, the
   default, or `arbitrage`). Most tuning values are also number entities on
   the dashboard.

Every entity LocalShift creates is listed in
[docs/ENTITY_REFERENCE.md](docs/ENTITY_REFERENCE.md).

### Dashboard (optional)

A ready-made dashboard ships at `custom_components/localshift/dashboard.yaml`,
built on LocalShift's own cards (no extra HACS cards needed).

1. Copy `custom_components/localshift/www/localshift-cards.js` to
   `<config>/www/localshift/localshift-cards.js`.
2. Under **Settings > Dashboards > Resources**, add
   `/local/localshift/localshift-cards.js` as a **JavaScript module**.
3. Register the dashboard in `configuration.yaml` and restart:

   ```yaml
   lovelace:
     mode: storage
     dashboards:
       local-shift:  # the URL path needs a hyphen
         mode: yaml
         filename: custom_components/localshift/dashboard.yaml
         title: LocalShift
         icon: mdi:battery-sync
   ```

The cards take an `entities:` map and `dw_start` / `dw_end`, so adjust them if
your Teslemetry or Amber entity ids differ from the defaults.

## Troubleshooting

Start with [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md). If entities show
as unavailable, check the integration shows as loaded under **Settings >
Devices & services**, then filter **Settings > System > Logs** for
`localshift`. When you open an issue, include your Home Assistant version, the
LocalShift version and the relevant log lines.

## Documentation

| Doc | Read it for |
|---|---|
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, tests, lint, and how PRs are reviewed |
| [docs/INDEX.md](docs/INDEX.md) | The full documentation index, by area of the code |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the forecast, optimizer, state machine and telemetry fit together |
| [docs/PLANNING_MODEL.md](docs/PLANNING_MODEL.md) | The optimizer's model: hard constraints, costs and the deadline |
| [docs/ENTITY_REFERENCE.md](docs/ENTITY_REFERENCE.md) | Every entity, with its states and attributes |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Common problems and how to diagnose them |
| [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) | Project structure, extension points, replay and the dead-code ratchet |
| [VISION.md](VISION.md) | Goals, constraints and direction |

## Contributing

Bug reports, fixes and ideas are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md)
before opening a pull request; it covers setup, the checks CI runs, and why
behaviour changes need replay evidence.

## License

[MIT](LICENSE)
