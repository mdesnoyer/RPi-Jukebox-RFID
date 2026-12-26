#!/usr/bin/env bash

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../../../../../../installation/includes/02_helpers.sh"

echo "Entering setup.inc.sh"

echo "Disabling login shell to be accessible over serial"

if [ "$(is_debian_version_at_least 12)" = true ]; then
    sudo raspi-config nonint do_serial_hw 0
    sudo raspi-config nonint do_serial_cons 1
else
    sudo raspi-config nonint do_serial 1
fi

echo "Enabling serial port hardware"
sudo raspi-config nonint set_config_var enable_uart 1 "$(get_boot_config_path)"

echo -e "\nREBOOT for changes to take effect!\n"

