#!/bin/bash
# Installs (or updates) the one systemd service that runs every bot. Run with sudo.
# Edit these if your layout differs.
CODE=/home/ubuntu/markov/code
RUN_AS=ubuntu
UNIT=neuraljohnson

# Notes on the settings below:
# - network-online.target: don't start until the network is actually up.
# - StartLimitIntervalSec=0: never give up restarting. Without it, systemd stops
#   after 5 starts in 10s and leaves the unit "failed" until a manual restart.
# - RestartSec=10: wait between restarts instead of the 100ms default.
# - python3 -u: output is unbuffered and goes to the journal (journalctl -u neuraljohnson).
# - Bots and channels are added with nj.py while it runs; it never needs a restart for that,
#   only after updating the code.
echo "[Unit]
Description=NeuralJohnson Markov bots
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$CODE
ExecStart=/usr/bin/python3 -u $CODE/nj.py run
User=$RUN_AS
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target" > /lib/systemd/system/$UNIT.service

# Reload so an existing unit picks up the new file, then restart to apply it.
systemctl daemon-reload
systemctl enable $UNIT.service
systemctl restart $UNIT.service
