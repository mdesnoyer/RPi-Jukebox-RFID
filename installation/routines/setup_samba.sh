#!/usr/bin/env bash

SMB_CONF="/etc/samba/smb.conf"
SMB_CONF_HEADER="## Jukebox Samba Config"

_samba_set_user() {
  print_lc "  Configure Samba"
  local SMB_PASSWD="${SMB_PASSWORD:-}"
  local audiofolders_path="${AUDIOFOLDERS_PATH:-${SHARED_PATH}/audiofolders}"
  local generated=false
  unset GENERATED_SMB_PASSWORD

  # Samba has not been configured
  if grep -q "$SMB_CONF_HEADER" "$SMB_CONF"; then
    print_lc "    Skipping. Already set up!"
  else
    if [[ -z "${SMB_PASSWD}" ]]; then
      if ! SMB_PASSWD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))') || [[ -z "${SMB_PASSWD}" ]]; then
        exit_on_error "ERROR: failed to generate samba password"
      fi
      generated=true
    fi

    # Create Samba user
    if ! printf '%s\n%s\n' "${SMB_PASSWD}" "${SMB_PASSWD}" | sudo smbpasswd -s -a "${CURRENT_USER}"; then
      exit_on_error "ERROR: failed to create samba user"
    fi
    if [[ "${generated}" == true ]]; then
      GENERATED_SMB_PASSWORD="${SMB_PASSWD}"
    fi

    sudo chown root:root $SMB_CONF
    sudo chmod 777 $SMB_CONF

    # Create Samba Mount Points
    sudo cat << EOF >> $SMB_CONF
${SMB_CONF_HEADER}
[phoniebox]
  comment=Pi Jukebox
  path=${audiofolders_path}
  browseable=Yes
  writeable=Yes
  only guest=no
  create mask=0660
  directory mask=0770
  public=no
EOF

    sudo chmod 644 $SMB_CONF
  fi
}

_samba_check() {
    print_verify_installation

    verify_apt_packages samba samba-common-bin

    verify_files_chown root root "${SMB_CONF}"

    local audiofolders_path="${AUDIOFOLDERS_PATH:-${SHARED_PATH}/audiofolders}"
    verify_file_contains_string "${SMB_CONF_HEADER}" "${SMB_CONF}"
    verify_file_contains_string "path=${audiofolders_path}" "${SMB_CONF}"
    verify_file_contains_string "create mask=0660" "${SMB_CONF}"
    verify_file_contains_string "directory mask=0770" "${SMB_CONF}"

    if ! (sudo pdbedit -L | grep -qw "^${CURRENT_USER}") ; then
        exit_on_error "ERROR: samba user not found"
    fi
}

_run_setup_samba() {
    _samba_set_user
    _samba_check
}

setup_samba() {
    if [ "$ENABLE_SAMBA" == true ] ; then
        run_with_log_frame _run_setup_samba "Install Samba"
    fi
}
