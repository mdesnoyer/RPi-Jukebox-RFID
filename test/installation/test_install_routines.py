import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[2]
ROUTINES = ROOT / 'installation' / 'routines'

HARNESS = r'''
source "$1"
log() { :; }
print_c() { printf '%s\n' "$1"; }
print_lc() { printf '%s\n' "$1"; }
exit_on_error() { printf 'ERROR: %s\n' "$1"; exit 1; }
run_with_log_frame() { "$1"; }
run_and_print_lc() { printf 'RUN'; printf ' %s' "$@"; printf '\n'; }
# Root rights are not needed for the test files
sudo() { if [[ "$1" == "chmod" ]]; then return 0; fi; "$@"; }
get_boot_config_path() { printf '%s\n' "$BOOT_CONFIG"; }
'''


def run(routine, code, tmp_path, env=None):
    return subprocess.run(
        ['bash', '-c', HARNESS + code, 'test-routine', str(ROUTINES / routine)],
        capture_output=True,
        env={**os.environ, 'BOOT_CONFIG': str(tmp_path / 'config.txt'), **(env or {})},
        text=True,
        check=False,
    )


def test_hifiberry_overlay_replaces_an_earlier_board(tmp_path):
    config = tmp_path / 'config.txt'
    config.write_text('dtparam=audio=off\ndtoverlay=hifiberry-dac\n')

    result = run('set_raspi_config.sh', '_set_hifiberry_overlay hifiberry-dacplus', tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_text() == 'dtparam=audio=off\ndtoverlay=hifiberry-dacplus\n'
    backups = list(tmp_path.glob('config.txt.backup.hifiberry_*'))
    assert len(backups) == 1
    assert 'dtoverlay=hifiberry-dac\n' in backups[0].read_text()


def test_hifiberry_overlay_is_added_once(tmp_path):
    config = tmp_path / 'config.txt'
    config.write_text('dtparam=audio=on\n')

    code = '_set_hifiberry_overlay hifiberry-amp3\n_set_hifiberry_overlay hifiberry-amp3'
    result = run('set_raspi_config.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_text() == 'dtparam=audio=on\ndtoverlay=hifiberry-amp3\n'
    assert not list(tmp_path.glob('config.txt.backup.*'))


def test_rfid_reader_setup_uses_the_chosen_reader(tmp_path):
    code = '''
INSTALLATION_PATH=/home/pi/RPi-Jukebox-RFID
ENABLE_RFID_READER=true
RFID_READER_MODULE=rc522_spi
ANSWER_FILE=""
setup_rfid_reader
'''
    result = run('setup_rfid_reader.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert ('RUN /home/pi/RPi-Jukebox-RFID/installation/components/setup_rfid_reader.sh '
            '--deps auto --reader rc522_spi') in result.stdout


def test_rfid_reader_setup_is_postponed_for_answer_file_installs(tmp_path):
    code = '''
INSTALLATION_PATH=/home/pi/RPi-Jukebox-RFID
ENABLE_RFID_READER=true
RFID_READER_MODULE=generic_usb
ANSWER_FILE=/home/pi/phoniebox.conf
FIN_MESSAGE=""
setup_rfid_reader
printf '%b\n' "$FIN_MESSAGE"
'''
    result = run('setup_rfid_reader.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'RUN' not in result.stdout
    assert 'systemctl --user stop jukebox-daemon' in result.stdout
    assert ('/home/pi/RPi-Jukebox-RFID/installation/components/setup_rfid_reader.sh '
            '--reader generic_usb') in result.stdout


def test_autohotspot_escapes_credentials_hides_password_from_log_and_restricts_mode(tmp_path):
    target = tmp_path / 'autohotspot'
    service = tmp_path / 'autohotspot.service'
    timer = tmp_path / 'autohotspot.timer'
    interfaces = tmp_path / 'interfaces'
    interfaces.write_text('')
    marker = tmp_path / 'pwned'
    ssid = f"Kid's|Box&\\[1]\\$({marker})"
    password = f"p'a;touch {marker};|&\\x[0]"

    code = f'''
log() {{ printf 'LOG: %s\\n' "$1"; }}
print_verify_installation() {{ :; }}
config_file_backup() {{ :; }}
verify_apt_packages() {{ :; }}
verify_service_enablement() {{ :; }}
verify_files_exists() {{ test -f "$1" || exit_on_error "missing $1"; }}
verify_file_contains_string() {{
    log "  Verify '$1' found in '$2'"
    grep -iwq "$1" "$2" || exit_on_error "missing $1"
}}
_get_last_ip_segment() {{ printf '10.0.0'; }}
systemctl() {{ :; }}
sudo() {{
    if [[ "$1" == "chown" ]]; then return 0; fi
    "$@"
}}
INSTALLATION_PATH="{ROOT}"
AUTOHOTSPOT_NETWORKMANAGER_RESOURCES_PATH="{ROOT}/resources/autohotspot/NetworkManager"
AUTOHOTSPOT_NETWORKMANAGER_CONNECTIONS_PATH="{tmp_path}/nm"
AUTOHOTSPOT_INTERFACES_CONF_FILE="{interfaces}"
AUTOHOTSPOT_TARGET_PATH="{target}"
AUTOHOTSPOT_SERVICE_PATH="{service}"
AUTOHOTSPOT_TIMER_PATH="{timer}"
AUTOHOTSPOT_SERVICE="autohotspot.service"
AUTOHOTSPOT_TIMER="autohotspot.timer"
AUTOHOTSPOT_PROFILE="Phoniebox"
AUTOHOTSPOT_IP="10.0.0.5"
WIFI_INTERFACE="wlan0"
export AUTOHOTSPOT_SSID AUTOHOTSPOT_PASSWORD
_install_autohotspot_NetworkManager
_autohotspot_check_NetworkManager
'''
    result = run(
        'setup_autohotspot_NetworkManager.sh',
        code,
        tmp_path,
        env={'AUTOHOTSPOT_SSID': ssid, 'AUTOHOTSPOT_PASSWORD': password},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert password not in result.stdout
    assert oct(target.stat().st_mode & 0o777) == oct(0o700)

    # Sourcing only the assignment block must recover the exact literal credentials without executing anything.
    extracted = '\n'.join(
        line for line in target.read_text().splitlines()
        if line.startswith(('ap_ssid=', 'ap_pw='))
    )
    eval_res = subprocess.run(
        ['bash', '-c', f'{extracted}\nprintf "%s\\0%s" "$ap_ssid" "$ap_pw"'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert eval_res.stdout == f'{ssid}\0{password}'
    assert not marker.exists()


def test_webapp_bundle_download_allows_dev_bundles_on_develop_and_gives_accurate_error(tmp_path):
    code = '''
GIT_BRANCH="future3/develop"
GIT_BRANCH_RELEASE="future3/main"
GIT_BRANCH_DEVELOP="future3/develop"
GIT_USER="MiczFlor"
GIT_UPSTREAM_USER="MiczFlor"
CI_RUNNING="false"
ENABLE_WEBAPP_PROD_DOWNLOAD="release-only"
_configure_webapp_bundle_download
printf 'MODE=%s\\n' "$ENABLE_WEBAPP_PROD_DOWNLOAD"
'''
    res = run('customize_options.sh', code, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert 'MODE=true' in res.stdout

    stub_commit = '0123456789abcdef0123456789abcdef01234567'
    err_code = f'''
INSTALLATION_PATH="{ROOT}"
ENABLE_WEBAPP_PROD_DOWNLOAD="release-only"
GIT_USER="MiczFlor"
GIT_REPO_NAME="RPi-Jukebox-RFID"
_jukebox_webapp_download() {{ return 1; }}
git() {{ printf '{stub_commit}\\n'; }}
python() {{ python3 "$@"; }}
_run_setup_jukebox_webapp
'''
    err_res = run('setup_jukebox_webapp.sh', err_code, tmp_path)
    assert err_res.returncode == 1
    assert stub_commit in err_res.stdout
    assert 'release-only' in err_res.stdout or 'ENABLE_WEBAPP_PROD_DOWNLOAD=true' in err_res.stdout
    assert 'bundle_webapp_and_release_v3.yml' in err_res.stdout
