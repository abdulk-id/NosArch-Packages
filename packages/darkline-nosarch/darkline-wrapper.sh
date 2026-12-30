#!/bin/sh
# Darkline's Linux updater only replaces installs with a user-owned receipt in
# $XDG_DATA_HOME/anomaly.darkline/install.json; a pacman install has none and
# falls back to "Download only". Force updates off so the app never offers a
# self-update that pacman cannot apply.
export READER_DISABLE_UPDATES=1
exec /usr/bin/darkline-desktop "$@"
