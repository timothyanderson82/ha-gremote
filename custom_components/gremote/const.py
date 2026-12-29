"""Constants for the G-Remote integration."""

from datetime import timedelta

DOMAIN = "gremote"

CONF_DEVICE_ID = "device_id"
CONF_TOKEN = "token"
CONF_URL = "url"

# Live IO states are cheap to read; diagnostics are cached by G-Web anyway.
POLL_INTERVAL = timedelta(seconds=30)
STATUS_INTERVAL = timedelta(minutes=15)
# Poll quickly while the gate moves after a trigger.
FAST_POLL_INTERVAL = timedelta(seconds=2)
FAST_POLL_DURATION = timedelta(seconds=90)
# How long a queued open or close waits for the gate to stop moving. A full
# run takes about 10 s, plus a few seconds before G-Web shows it.
QUEUE_TIMEOUT = timedelta(seconds=60)

MANUFACTURER = "Centurion Systems"
