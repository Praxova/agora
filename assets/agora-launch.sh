#!/usr/bin/env bash
# Agora GUI launcher — activates venv and runs agora-gui
# TODO: Fix env var loading for desktop icon launch
cd /home/alton/projects/agora
source .venv/bin/activate
exec agora-gui "$@"
