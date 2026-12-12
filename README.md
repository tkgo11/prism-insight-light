# PRISM-INSIGHT Light

PRISM-INSIGHT Light is a small, trading-runtime-focused fork of the original PRISM-INSIGHT project.

- 🇰🇷 Korean guide: [README.ko.md](README.ko.md)
- 🇺🇸 English guide: [README.en.md](README.en.md)

## Respect the original creator

This repository is based on the original work by **dragon1086**:

- Original project: <https://github.com/dragon1086/prism-insight>
- Sponsor the original creator: <https://github.com/sponsors/dragon1086>

If this lightweight version is useful to you, please also visit the original project and consider supporting the original creator.

## What this fork focuses on

This fork keeps the core subscriber runtime:

```text
GCP Pub/Sub -> signal validation -> KIS Korean/US stock execution
```

For setup, signal format, Docker usage, and verification commands, choose one of the language-specific guides above.

## Pub/Sub readiness at startup

`bash run.sh` runs one Pub/Sub consume-permission check with the runtime's Python interpreter and `.env` settings. Exported variables take precedence over `.env`. A successful check prints one `READY:` line. If the check fails or times out, the launcher prints its diagnosis in a warning block and starts the runtime so startup can proceed for stop-loss protection.

- `PRISM_READINESS_TIMEOUT_SECONDS` sets the check's process timeout in seconds. The default is 20 seconds. Use a positive number, including a decimal if needed. Invalid values use the default.
- `PRISM_STRICT_READINESS=1` makes the launcher exit non-zero before starting the runtime if readiness cannot be confirmed. Leave it at the default `0` for deployments that need to start during a Pub/Sub outage.
