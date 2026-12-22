# Changelog

## 2026-10-16 source update

- Pin the upstream JBD component warning fix and recent compatible BLE/parser changes.
- Run native collector assertions with memory instrumentation and static analysis.
- Correct the compiler badge and document governance, conduct contact and roadmap.

Upgrade: retain the current private device configuration and rollback image.
Build with the documented locked compiler; CI does not authorize flashing.
The component pin changes upstream BLE frame handling; confirm readings and
recovery on the intended hardware before operational acceptance.

Security: no assigned runtime vulnerability identifier is addressed here.


All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.5.0] - 2026-12-21

### Changed
- Report `soc_total` and estimated pack SOC as the 95th percentile of fresh member SOCs instead of a trimmed mean, preventing one low member from dominating the displayed series charge.
- Advance the CI-only Linux compiler to the upstream ESPHome 2026.11.0b1 prerelease; keep all three firmware configurations and the generated maximum-cell compile required.
- Regenerate complete compiler hashes with Linux-scoped `.github/pyproject.toml` metadata, preserving Linux x86_64 and aarch64 dependency branches.
- Use the available Clang compiler for fuzz builds and verify its manifest declaration during deterministic seed replay. Sanitizer checks and mutation budgets are unchanged.

### Upgrade

Copy the three series configurations, `packages/` and `components/` from the
released archive over the previous copy, keep the existing private device
configuration and the previous firmware image for rollback, and build with the
locked compiler the layout documents. The ESPHome compiler base moved to the
2026.11.0b1 prerelease and the upstream JBD component pin moved with it, so a
build from these sources is a different binary: confirm readings, member SOC and
recovery on the intended hardware before the profile is adopted, and keep in
mind that CI does not authorize flashing.

### Security
- Select upstream-compatible Pillow 13.0.0 and filelock 4.2.6 in the compiler lock, addressing issue #108 without dependency overrides. This does not update or flash installed devices.
- Require a private API encryption key and encrypted native OTA in all firmware
  profiles. Remove HTTP/captive-portal management and use a separate recovery-AP
  password. Existing devices need the [documented migration](docs/firmware-access.md)
  before installing this profile; browser management is no longer available.
- Hash-lock the Linux CPython 3.12 firmware compiler and build backends. Use the
  official ESPHome 2026.10.0b1 prerelease constraints to remove the vulnerable
  Starlette pin, and reject unsupported installer platforms before pip runs.

## [1.0.1] - 2026-03-29

### Added
- `commit.sh` and `release.sh` helper scripts
- Additional badges in README
- Cross-reference to dbus-mqtt-battery

## [1.0.0] - 2026-03-25

### Added
- Initial release
- ESP32 Bluetooth proxy for JBD BMS
- MQTT publishing to Venus OS
- Support for multiple BMS units
- Cell voltage monitoring
- Temperature sensors
- SoC and capacity reporting
- Charge/discharge status

[1.5.0]: https://github.com/victron-venus/esphome-jbd-bms-mqtt/releases/tag/v1.5.0
[1.0.1]: https://github.com/victron-venus/esphome-jbd-bms-mqtt/releases/tag/v1.0.1
[1.0.0]: https://github.com/victron-venus/esphome-jbd-bms-mqtt/releases/tag/v1.0.0
