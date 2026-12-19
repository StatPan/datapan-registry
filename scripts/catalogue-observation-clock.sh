#!/usr/bin/env bash
# The independent sensors never dispatch. The native collector owns recovery.
set -euo pipefail
exec python3 scripts/catalogue_observation_clock.py "$1"
