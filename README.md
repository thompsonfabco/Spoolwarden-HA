# Spoolwarden for Home Assistant

Spoolwarden adds the Hub and its printers to Home Assistant. The integration uses the Hub's viewer pairing and presents read-only entities.

## Install and pair

1. Copy `custom_components/spoolwarden` into `custom_components` in your Home Assistant configuration directory. Restart Home Assistant.
2. On the Hub, open **Devices → Link Home Assistant** or run `sudo spoolwarden pair --home-assistant` to get the address, code and certificate fingerprint.
3. In Home Assistant, use the discovered Spoolwarden Hub or go to **Settings → Devices & services → Add integration → Spoolwarden** and enter the Hub address. Manual setup also works on networks that block multicast discovery.
4. Compare the certificate fingerprints. Confirm the match and enter the six-digit Home Assistant pairing code.

The Hub device shows update information, health checks, disk usage, low-spool count and filament used this month. Each printer has job and temperature sensors, a sensor for each reported slot, and a camera when supported by the Hub. HLS cameras use FFmpeg for image decoding.

Hub alerts appear on the Home Assistant event bus as `spoolwarden_alert`, with `key`, `title`, `text`, `subject` and the Hub's Home Assistant `entry_id`. To trigger an automation when a printer runs out of filament, use an event trigger with the following matching data.

```yaml
triggers:
  - trigger: event
    event_type: spoolwarden_alert
    event_data:
      key: runout
```

Use **Reconfigure** in Home Assistant if the Hub address changes. If you replace the Hub certificate, compare the new fingerprint with the value on the Hub before confirming it. Remove the pairing in the Hub's **Devices** list if you want to revoke its credentials.
