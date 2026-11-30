#!/bin/sh
set -eu

python3 -m omniremote.addon_options /data/options.json /data/config.yaml
exec python3 -m omniremote serve --config /data/config.yaml
