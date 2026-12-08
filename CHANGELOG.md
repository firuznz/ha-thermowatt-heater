# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] - 2026-12-08

### Added

- `Antibacterial cycle` binary sensor: on while the heater runs its anti-legionella cycle
  (bit 8 of `WaterHeaterSts`; seen as 41 while the tank is taken to ~67 °C for about 2 h)
- `Status code` diagnostic sensor: the raw `WaterHeaterSts` value, to help decode other bits

### Changed

- Entity names no longer repeat the device name: "Hot Water Heating" instead of
  "water heater Boiler water heater Heating". The water heater entity takes the device name.
  Existing entity IDs are kept (same unique IDs); rename them in HA if you like.

---

## [1.5.0] - 2026-12-05

### Security

- TLS certificates of the Thermowatt API are verified again (was `verify=False`, exposing the login and tokens to anyone on the network path)
- Account password is passed to the bridge via the environment instead of the command line
- Removed the unused AWS IoT client certificate/key from the repository and image

### Added

- `Problem` diagnostic binary sensor: on when the heater reports error codes (codes as attributes)

### Fixed

- Commands check the cloud's reply: a rejected or failed command no longer shows as done in HA (it re-polls instead)
- Polling and commands no longer use the shared HTTP session at the same time (lock)
- HTTP requests time out after 30 s instead of possibly hanging forever
- "API requests today" survives restarts and resets at local midnight (was UTC midnight)
- Unknown mode codes are no longer shown as `Off`; they are logged instead

### Removed

- Upstream's `mirror-to-beta` workflow (not applicable to this fork)

---

## [1.3.0] - 2026-01-27

### Removed

- AWS MQTT bridge for real-time status updates
- Certificate-based AWS IoT authentication

### Added

- Added polling loop to avoid rate limiting issues

### Fixed

- Rate limiting issues from frequent API polling, by performing polling in the correct, acceptable way.

---

## [1.2.0] - 2026-01-25

### Added

- AWS MQTT bridge for real-time status updates (replaces polling)
- Support for multiple devices with per-device AWS MQTT clients
- Certificate-based AWS IoT authentication
- Command cooldown mechanism to prevent stale status updates after commands

### Changed

- Commands now use REST API (matching app behavior)
- Status updates come from AWS MQTT instead of polling
- Removed polling loop to avoid rate limiting issues
- Updated status format handling to match AWS MQTT format

### Fixed

- Rate limiting issues from frequent API polling
- Status update cooldown after commands to prevent stale values overwriting optimistic updates

---

## [1.1.1] - 2026-01-24

### Changed

- Polling interval set to 60 seconds
- Updated HomeAssistant mode names to match app behavior

---

## [1.1.0] - 2026-01-24

### Changed

- Upgraded to support breaking backend changes observed after the release of app version 3.14

---

## [1.0.0] - 2026-01-18

### Added

- Initial release
- Basic MQTT bridge functionality
- Home Assistant discovery integration
- Support for temperature and mode control

---

[1.2.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.1.1...1.2.0
[1.1.1]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.1.0...1.1.1
[1.1.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.0.0...1.1.0
[1.0.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/releases/tag/1.0.0
