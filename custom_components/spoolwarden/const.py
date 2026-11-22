"""Spoolwarden config entry fields."""

import json
from pathlib import Path

DOMAIN = "spoolwarden"
# One place for the version: manifest.json.
VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))["version"]
CONF_ORIGIN = "origin"
CONF_FINGERPRINT = "fingerprint"
CONF_VIEWER_TOKEN = "viewer_token"
