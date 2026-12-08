# OyMessage for Hermes

OyMessage connects a Hermes profile to the OyMessage web app. It provides Home panels, mini apps, artifacts, OpenUI card tools, pairing, push notifications, and the browser bridge used by the app.

## Install

```bash
hermes plugins install oysana/oymessage-hermes-plugin --enable --force && hermes oymessage setup
```

Hermes prints a one-time connection link. Open it in the browser you want to connect. For another browser or a phone, run `hermes oymessage pair`.

## What it does

- Runs a local bridge through `hermes serve` on the configured port.
- Exchanges each one-time pairing ticket for one revocable browser key. Only SHA-256 digests are stored on the host.
- Restricts every browser key to the Hermes profiles named when it was created.
- Provides agent tools whose names start with `oy_` for panels, mini apps, artifacts, tasks, usage, weather, and approved HTTP JSON reads.
- Sends push notifications only to browsers paired with the same profile.

OyMessage does not send telemetry. It does not read `.env`, `auth.json`, browser profiles, keychains, or other credential stores. It makes no third-party network service account for the user. Network exposure is explicit: same-computer use stays on loopback, and remote use needs the HTTPS route the operator chooses during setup.

## Safety notes

The bridge can drive the connected Hermes profile through the pairing-scoped methods listed in the source. Connect only browsers you control. Revoke one with `hermes oymessage devices --revoke <id>`, or revoke all with `hermes oymessage pair --revoke`.

This repository is the minimal public distribution of the plugin. It intentionally excludes the private product monorepo, research archive, prompts, and deployment state.
