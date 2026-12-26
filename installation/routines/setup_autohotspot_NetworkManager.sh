#!/usr/bin/env bash

AUTOHOTSPOT_NETWORKMANAGER_RESOURCES_PATH="${INSTALLATION_PATH}/resources/autohotspot/NetworkManager"
AUTOHOTSPOT_NETWORKMANAGER_CONNECTIONS_PATH="/etc/NetworkManager/system-connections"

_autohotspot_escape_single_quoted() {
    local value="$1"
    printf '%s' "${value//\'/\'\\\'\'}"
}

_autohotspot_escape_sed_replacement() {
    local value="$1"
    value="${value//\\/\\\\}"
    value="${value//&/\\&}"
    value="${value//|/\\|}"
    printf '%s' "${value}"
}

_install_autohotspot_NetworkManager() {
    # configure interface conf
    config_file_backup "${AUTOHOTSPOT_INTERFACES_CONF_FILE}"
    sudo rm "${AUTOHOTSPOT_INTERFACES_CONF_FILE}"
    sudo touch "${AUTOHOTSPOT_INTERFACES_CONF_FILE}"

    # create service to trigger hotspot
    local ip_without_last_segment
    local escaped_ssid
    local escaped_pw
    local sed_ssid
    local sed_pw
    ip_without_last_segment=$(_get_last_ip_segment "$AUTOHOTSPOT_IP")
    escaped_ssid=$(_autohotspot_escape_single_quoted "${AUTOHOTSPOT_SSID}")
    escaped_pw=$(_autohotspot_escape_single_quoted "${AUTOHOTSPOT_PASSWORD}")
    sed_ssid=$(_autohotspot_escape_sed_replacement "${escaped_ssid}")
    sed_pw=$(_autohotspot_escape_sed_replacement "${escaped_pw}")
    sudo cp "${AUTOHOTSPOT_NETWORKMANAGER_RESOURCES_PATH}"/autohotspot "${AUTOHOTSPOT_TARGET_PATH}"
    # Restrict permissions before writing the hotspot password.
    sudo chown root:root "${AUTOHOTSPOT_TARGET_PATH}"
    sudo chmod 0700 "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%WIFI_INTERFACE%%|${WIFI_INTERFACE}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_PROFILE%%|${AUTOHOTSPOT_PROFILE}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_SSID%%|${sed_ssid}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_PASSWORD%%|${sed_pw}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_IP%%|${AUTOHOTSPOT_IP}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%IP_WITHOUT_LAST_SEGMENT%%|${ip_without_last_segment}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_TIMER_NAME%%|${AUTOHOTSPOT_TIMER}|g" "${AUTOHOTSPOT_TARGET_PATH}"
    sudo chmod 0700 "${AUTOHOTSPOT_TARGET_PATH}"

    sudo cp "${AUTOHOTSPOT_NETWORKMANAGER_RESOURCES_PATH}"/autohotspot.service "${AUTOHOTSPOT_SERVICE_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_SCRIPT%%|${AUTOHOTSPOT_TARGET_PATH}|g" "${AUTOHOTSPOT_SERVICE_PATH}"

    sudo cp "${AUTOHOTSPOT_NETWORKMANAGER_RESOURCES_PATH}"/autohotspot.timer "${AUTOHOTSPOT_TIMER_PATH}"
    sudo sed -i "s|%%AUTOHOTSPOT_SERVICE%%|${AUTOHOTSPOT_SERVICE}|g" "${AUTOHOTSPOT_TIMER_PATH}"


    sudo systemctl unmask "${AUTOHOTSPOT_SERVICE}"
    sudo systemctl unmask "${AUTOHOTSPOT_TIMER}"
    sudo systemctl disable "${AUTOHOTSPOT_SERVICE}"
    sudo systemctl enable "${AUTOHOTSPOT_TIMER}"
}

_uninstall_autohotspot_NetworkManager() {
    # clear autohotspot configurations made from past installation

    # stop services and clear services
    if systemctl list-unit-files "${AUTOHOTSPOT_SERVICE}" >/dev/null 2>&1 ; then
        sudo systemctl stop "${AUTOHOTSPOT_TIMER}"
        sudo systemctl disable "${AUTOHOTSPOT_TIMER}"
        sudo systemctl stop "${AUTOHOTSPOT_SERVICE}"
        sudo systemctl disable "${AUTOHOTSPOT_SERVICE}"
        sudo rm "${AUTOHOTSPOT_SERVICE_PATH}"
        sudo rm "${AUTOHOTSPOT_TIMER_PATH}"
    fi

    if [ -f "${AUTOHOTSPOT_TARGET_PATH}" ]; then
        sudo rm "${AUTOHOTSPOT_TARGET_PATH}"
    fi

    sudo rm -f "${AUTOHOTSPOT_NETWORKMANAGER_CONNECTIONS_PATH}/${AUTOHOTSPOT_PROFILE}*"

    # remove config files
    config_file_revert "${AUTOHOTSPOT_INTERFACES_CONF_FILE}"
}

_autohotspot_check_NetworkManager() {
    print_verify_installation

    verify_apt_packages iw

    verify_service_enablement "${AUTOHOTSPOT_SERVICE}" disabled
    verify_service_enablement "${AUTOHOTSPOT_TIMER}" enabled

    verify_files_exists "${AUTOHOTSPOT_INTERFACES_CONF_FILE}"

    local ip_without_last_segment=$(_get_last_ip_segment $AUTOHOTSPOT_IP)
    verify_files_exists "${AUTOHOTSPOT_TARGET_PATH}"
    verify_file_contains_string "wdev0='${WIFI_INTERFACE}'" "${AUTOHOTSPOT_TARGET_PATH}"
    verify_file_contains_string "ap_profile_name='${AUTOHOTSPOT_PROFILE}'" "${AUTOHOTSPOT_TARGET_PATH}"
    local escaped_ssid
    local escaped_pw
    escaped_ssid=$(_autohotspot_escape_single_quoted "${AUTOHOTSPOT_SSID}")
    escaped_pw=$(_autohotspot_escape_single_quoted "${AUTOHOTSPOT_PASSWORD}")
    log "  Verify 'ap_ssid' is configured in '${AUTOHOTSPOT_TARGET_PATH}'"
    if ! printf "ap_ssid='%s'\n" "${escaped_ssid}" | sudo grep -Fxqf - "${AUTOHOTSPOT_TARGET_PATH}"; then
        exit_on_error "ERROR: 'ap_ssid' not found in '${AUTOHOTSPOT_TARGET_PATH}'"
    fi
    log "  CHECK"
    log "  Verify 'ap_pw' is configured in '${AUTOHOTSPOT_TARGET_PATH}'"
    if ! printf "ap_pw='%s'\n" "${escaped_pw}" | sudo grep -Fxqf - "${AUTOHOTSPOT_TARGET_PATH}"; then
        exit_on_error "ERROR: 'ap_pw' not found in '${AUTOHOTSPOT_TARGET_PATH}'"
    fi
    log "  CHECK"
    verify_file_contains_string "ap_ip='${AUTOHOTSPOT_IP}" "${AUTOHOTSPOT_TARGET_PATH}" #intentional "open end"
    verify_file_contains_string "ap_gate='${ip_without_last_segment}" "${AUTOHOTSPOT_TARGET_PATH}" #intentional "open end"
    verify_file_contains_string "timer_service_name='${AUTOHOTSPOT_TIMER}'" "${AUTOHOTSPOT_TARGET_PATH}"

    verify_files_exists "${AUTOHOTSPOT_SERVICE_PATH}"
    verify_file_contains_string "ExecStart=${AUTOHOTSPOT_TARGET_PATH}" "${AUTOHOTSPOT_SERVICE_PATH}"

    verify_files_exists "${AUTOHOTSPOT_TIMER_PATH}"
    verify_file_contains_string "Unit=${AUTOHOTSPOT_SERVICE}" "${AUTOHOTSPOT_TIMER_PATH}"
}

_run_setup_autohotspot_NetworkManager() {
    log "Install AutoHotspot NetworkManager"
    _get_interface
    _uninstall_autohotspot_NetworkManager
    _install_autohotspot_NetworkManager
    _autohotspot_check_NetworkManager
}
