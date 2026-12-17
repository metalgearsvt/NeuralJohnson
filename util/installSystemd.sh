#!/bin/bash

echo "Input username: "
read user

# Notes on the settings below:
# - network-online.target: don't start until the network is actually up.
#   (After=multi-user.target was removed: combined with WantedBy=multi-user.target
#   it formed an ordering cycle that could stop the bot starting at boot.)
# - StartLimitIntervalSec=0: never give up restarting. Without it, systemd stops
#   after 5 starts in 10s and leaves the unit "failed" until a manual restart.
# - RestartSec=10: wait between restarts instead of the 100ms default.
# - python3 -u and no StandardInput=tty-force: output is unbuffered and goes to
#   the journal (journalctl -u $user) instead of /dev/console.
echo "[Unit]
Description=$user's Markov Bot
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=/home/ubuntu/markov/$user/
ExecStart=/usr/bin/python3 -u /home/ubuntu/markov/$user/markovChain.py
User=ubuntu
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target" > /lib/systemd/system/$user.service;


# Reload so an existing unit picks up the new file, then restart to apply it.
systemctl daemon-reload;
systemctl enable $user.service;
systemctl restart $user.service;
