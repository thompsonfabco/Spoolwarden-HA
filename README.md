# Spoolwarden for Home Assistant

Spoolwarden adds the Hub and its printers to Home Assistant. The integration uses the Hub's viewer pairing and presents read-only entities.

## Install and pair

1. Copy `custom_components/spoolwarden` into `custom_components` in your Home Assistant configuration directory. Restart Home Assistant.
2. On the Hub, run `sudo spoolwarden pair --home-assistant`. It prints a pairing link that starts with `fkit://pair`, a six-digit code, the Hub's certificate fingerprint and the time the code expires.
3. In Home Assistant, go to **Settings → Devices & services → Add integration → Spoolwarden**. Paste the whole link, or type the Hub's host name or IP address. Without a port the integration tries 443, then 8710; add `:port` for any other. A Hub found by discovery also appears there. Manual setup works on networks that block multicast discovery.
4. A pasted link carries the fingerprint, so the integration checks it against the Hub's certificate itself. With a typed address, compare the fingerprint shown with the one the Hub printed and tick the box. Then enter the six-digit code.

Use the code from `--home-assistant`. A code from the phone pairing would give Home Assistant full access, so the integration checks the new token is read-only and refuses it (and hands it back to the Hub) if it is not.

The Hub device shows update information, health checks, disk usage, low-spool count and filament used this month. Each printer has job and temperature sensors, a sensor for each reported slot, and a camera when supported by the Hub. HLS cameras use FFmpeg for image decoding.

Hub alerts appear on the Home Assistant event bus as `spoolwarden_alert`, with `key`, `title`, `text`, `subject` and the Hub's Home Assistant `entry_id`. To trigger an automation when a printer runs out of filament, use an event trigger with the following matching data.

```yaml
triggers:
  - trigger: event
    event_type: spoolwarden_alert
    event_data:
      key: runout
```

Use **Reconfigure** in Home Assistant if the Hub address changes. If you replace the Hub certificate, compare the new fingerprint with the value on the Hub before confirming it. To revoke the credentials, run `sudo spoolwarden devices` on the Hub to find the Home Assistant pairing, then `sudo spoolwarden devices forget <device>`.

## Tests

The tests start Home Assistant and a local TLS server posing as a Hub, so they need Linux and `ffmpeg` on `PATH`. They do not run on Windows. Install the pinned versions in a virtual environment and run from the repository root:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m unittest discover -s tests
```
