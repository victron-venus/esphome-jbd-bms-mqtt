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

## [1.5.1] - Unreleased

### Changed

- ci: render the toolkit pin at 20b6abe6 (#238)
- ci: render the toolkit pin at 7bfbe9d9 (#237)
- ci: render the toolkit pin at 909a3f8a (#236)
- ci: render the toolkit pin at 6c521c07 (#234)
- ci: render the toolkit pin at 231c9f82 (#233)
- fix(fuzz): create the build directory without a shell program (#232)
- feat(release): migrate to the versioned release pipeline (#230)
- ci: render the toolkit pin at d6d58413 (#228)
- ci: render the toolkit pin at 9b25982f (#227)
- ci: render the toolkit pin at e85d150a (#225)
- ci: render the toolkit pin at f10f62fe (#224)
- chore(deps): refresh pip-compile outputs application dependencies (#223)
- ci: render the toolkit pin at e8b0536b (#222)
- chore(deps): update github actions and reusable workflows (#221)
- ci: render the toolkit pin at cb4d137b (#220)
- ci: state the Clang the validation suite compiles with (#219)
- ci: render the toolkit pin at f54b96a9 (#218)
- ci: render the toolkit pin at 16fa162d (#217)
- ci: render the toolkit pin at 938ad185 (#216)
- ci: render the toolkit pin at fb307909 (#215)
- ci: render the toolkit pin at ef16a77c (#214)
- ci: render the toolkit pin at 9a977edb (#213)
- ci: render the toolkit pin at 519b64d2 (#212)
- ci: render the toolkit pin at 4f9519d2 (#211)
- ci: render the toolkit pin at 193c1c98 (#210)
- ci: render the toolkit pin at 5dbab6f5 (#209)
- ci: render the toolkit pin at 83e3e723 (#207)
- ci: render the toolkit pin at 6340be59 (#206)
- ci: render at toolkit 89b4bf4a (#205)
- chore(deps): update github actions and reusable workflows (#204)
- ci: render at toolkit 8b4c4f83 (#203)
- chore(deps): update github actions and reusable workflows (#201)
- ci: call the ladder at the revision the rest of the tree runs (#202)
- ci(scorecard): take the scanner toolchain from the module it builds (#200)
- chore(deps): update github actions and reusable workflows (#199)
- ci: render at toolkit 4ca9fd7b (six-tier runner ladder) (#198)
- ci: re-vendor onto the 955981c5 toolkit and its bundles (#197)
- ci: re-vendor onto the f4e4630b toolkit and its bundles (#196)
- ci: pin the runner ladder to dcfc971a (#195)
- ci: pin the runner ladder to 70e50681 (#194)
- chore(deps): update application dependencies (#193)
- ci: pin the runner ladder to the merged toolkit revision (#192)
- ci: unify the toolkit pin and record it (#191)
- chore(deps): update github actions and reusable workflows (#190)
- ci: pin the runner ladder at 2ebd427 (#189)
- chore(deps): update github actions and reusable workflows (#188)
- ci: point the runner ladder at the revision that cancels only stuck tiers (#187)
- ci: re-render the vendored toolkit helpers (#186)
- ci: align the recorded toolkit revision with the workflow pin (#185)
- chore(ci): retarget local workflow toolkit pins to current revision (#184)
- chore(ci): sync the generated workflows to the current toolkit (#183)
- ci: pin the runner ladder to the release that binds each ladder to its own tiers (#181)
- chore(ci): pin the v0.1.18 toolkit revision and re-render (#180)
- ci: run ESPHome config validation on the shared runner ladder (#179)
- chore(deps): update github actions and reusable workflows (#178)
- chore(deps): update github actions and reusable workflows (#177)
- chore(deps): update github actions and reusable workflows (#176)
- chore: ignore AGENTS.md and logs directory
- chore(deps): update github actions and reusable workflows (#175)
- chore(deps): update github actions and reusable workflows (#174)
- and 194 further commit(s) between `v1.5.0` and the default branch.

### Upgrade

TODO(release-owner)

### Security

TODO(release-owner)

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
