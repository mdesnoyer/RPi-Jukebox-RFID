import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]
HELPERS = ROOT / 'installation' / 'includes' / '02_helpers.sh'
SETUP_AUTOHOTSPOT = ROOT / 'installation' / 'routines' / 'setup_autohotspot.sh'
SETUP_DHCPCD = ROOT / 'installation' / 'routines' / 'setup_autohotspot_dhcpcd.sh'
HOSTAPD_TEMPLATE = ROOT / 'resources' / 'autohotspot' / 'dhcpcd' / 'hostapd.conf'

HARNESS = r'''
source "$1"
source "$2"
source "$3"
log() { printf '%s\n' "$1" >> "$LOG_FILE"; }
print_c() { printf '%s\n' "$1" >> "$PRINT_C_FILE"; }
print_lc() { printf '%s\n' "$1" >> "$PRINT_LC_FILE"; }
exit_on_error() { printf 'ERROR: %s\n' "$1" >> "$PRINT_LC_FILE"; exit 1; }
verify_apt_packages() { :; }
verify_service_enablement() { :; }
sudo() {
    local arg
    for arg in "$@"; do
        if [[ "$arg" != "$REPO_ROOT" && "$arg" != "$REPO_ROOT"/* && "$arg" != "$WORK_DIR" && "$arg" != "$WORK_DIR"/* ]] \
           && [[ "$arg" == /etc/* || "$arg" == /usr/* ]]; then
            printf 'UNEXPECTED_SYSTEM_PATH: %s\n' "$arg" >&2
            exit 99
        fi
    done
    {
        printf 'SUDO'
        printf '\x1f%s' "$@"
        printf '\x1e'
    } >> "$SUDO_LOG"
    case "$1" in
        systemctl|chown|chmod) return 0 ;;
        *) "$@" ;;
    esac
}
INSTALLATION_PATH="$REPO_ROOT"
AUTOHOTSPOT_DHCPCD_RESOURCES_PATH="$REPO_ROOT/resources/autohotspot/dhcpcd"
AUTOHOTSPOT_INTERFACES_CONF_FILE="$WORK_DIR/interfaces"
AUTOHOTSPOT_DNSMASQ_CONF_FILE="$WORK_DIR/dnsmasq.conf"
AUTOHOTSPOT_HOSTAPD_CONF_FILE="$WORK_DIR/hostapd.conf"
AUTOHOTSPOT_HOSTAPD_DAEMON_CONF_FILE="$WORK_DIR/default-hostapd"
AUTOHOTSPOT_DHCPCD_CONF_FILE="$WORK_DIR/dhcpcd.conf"
AUTOHOTSPOT_TARGET_PATH="$WORK_DIR/autohotspot"
AUTOHOTSPOT_SERVICE_DAEMON="autohotspot-daemon.service"
AUTOHOTSPOT_SERVICE_DAEMON_PATH="$WORK_DIR/autohotspot-daemon.service"
AUTOHOTSPOT_SERVICE="autohotspot.service"
AUTOHOTSPOT_SERVICE_PATH="$WORK_DIR/autohotspot.service"
AUTOHOTSPOT_TIMER="autohotspot.timer"
AUTOHOTSPOT_TIMER_PATH="$WORK_DIR/autohotspot.timer"
WIFI_INTERFACE="wlan0"
AUTOHOTSPOT_IP="10.0.0.1"
AUTOHOTSPOT_COUNTRYCODE="DE"
'''


def _run_dhcpcd(work_dir: Path, code: str, ssid: str, password: str, existing_hostapd=None):
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / 'interfaces').write_text('', encoding='utf-8')
    hostapd_conf = work_dir / 'hostapd.conf'
    if existing_hostapd is not None:
        hostapd_conf.write_text(existing_hostapd, encoding='utf-8')

    files = {
        'hostapd_conf': hostapd_conf,
        'log': work_dir / 'log.txt',
        'print_c': work_dir / 'print_c.txt',
        'print_lc': work_dir / 'print_lc.txt',
        'sudo_log': work_dir / 'sudo.log',
    }
    for key in ('log', 'print_c', 'print_lc', 'sudo_log'):
        files[key].write_text('', encoding='utf-8')

    environment = dict(os.environ)
    environment.update({
        'LC_ALL': 'C',
        'REPO_ROOT': str(ROOT),
        'WORK_DIR': str(work_dir),
        'LOG_FILE': str(files['log']),
        'PRINT_C_FILE': str(files['print_c']),
        'PRINT_LC_FILE': str(files['print_lc']),
        'SUDO_LOG': str(files['sudo_log']),
        'AUTOHOTSPOT_SSID': ssid,
        'AUTOHOTSPOT_PASSWORD': password,
    })
    result = subprocess.run(
        [
            'bash',
            '-c',
            HARNESS + code,
            'test-autohotspot-dhcpcd',
            str(HELPERS),
            str(SETUP_AUTOHOTSPOT),
            str(SETUP_DHCPCD),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )
    return result, files


def test_hostapd_conf_substitutes_special_characters_literally(tmp_path):
    ssid = 'Box|&\\\'"$`[0]\\1'
    password = 'pw|&\\\'"$`[0]\\1&ok'
    code = '_install_autohotspot_dhcpcd\n_autohotspot_check_dhcpcd\n'

    result, files = _run_dhcpcd(tmp_path, code, ssid, password)

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    template_text = HOSTAPD_TEMPLATE.read_text(encoding='utf-8')
    rendered_text = files['hostapd_conf'].read_text(encoding='utf-8')
    assert rendered_text.endswith('\n') == template_text.endswith('\n')
    rendered_lines = rendered_text.splitlines()
    assert len(rendered_lines) == len(template_text.splitlines())
    assert rendered_lines.count(f'ssid={ssid}') == 1
    assert rendered_lines.count(f'wpa_passphrase={password}') == 1
    assert 'interface=wlan0' in rendered_lines
    assert 'country_code=DE' in rendered_lines
    assert '%%' not in rendered_text

    sudo_log = files['sudo_log'].read_text(encoding='utf-8')
    assert ssid not in sudo_log
    assert password not in sudo_log
    for key in ('log', 'print_c', 'print_lc'):
        assert password not in files[key].read_text(encoding='utf-8')
    assert password not in result.stdout
    assert password not in result.stderr


def test_hostapd_conf_does_not_expand_placeholder_in_ssid(tmp_path):
    ssid = '%%AUTOHOTSPOT_PASSWORD%%'
    password = 'DistinctPass99'
    code = '_install_autohotspot_dhcpcd\n_autohotspot_check_dhcpcd\n'

    result, files = _run_dhcpcd(tmp_path, code, ssid, password)

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    rendered_lines = files['hostapd_conf'].read_text(encoding='utf-8').splitlines()
    assert f'ssid={ssid}' in rendered_lines
    assert f'wpa_passphrase={password}' in rendered_lines
    assert f'ssid={password}' not in rendered_lines


@pytest.mark.parametrize('ssid,password', [
    ('Box\nmacaddr_acl=1', 'ValidPass123'),
    ('Box\rname', 'ValidPass123'),
    ('Box\tname', 'ValidPass123'),
    ('Box\x7fname', 'ValidPass123'),
    ('ValidBox', 'ValidPass\nmacaddr_acl=1'),
    ('ValidBox', 'ValidPass\r123'),
    ('ValidBox', 'ValidPass\x1b123'),
])
def test_hostapd_conf_rejects_control_characters_without_writing(tmp_path, ssid, password):
    result, files = _run_dhcpcd(tmp_path, '_install_autohotspot_dhcpcd', ssid, password)

    assert result.returncode == 1, result.stderr
    assert 'UNEXPECTED_SYSTEM_PATH' not in result.stderr
    assert not files['hostapd_conf'].exists()
    assert not (tmp_path / 'hostapd.conf.remove').exists()
    assert 'ERROR:' in files['print_lc'].read_text(encoding='utf-8')


def test_hostapd_conf_rejects_control_characters_without_overwriting_existing(tmp_path):
    result, files = _run_dhcpcd(
        tmp_path,
        '_install_autohotspot_dhcpcd',
        'ValidBox',
        'ValidPass\nmacaddr_acl=1',
        existing_hostapd='existing=1\n',
    )

    assert result.returncode == 1, result.stderr
    assert 'UNEXPECTED_SYSTEM_PATH' not in result.stderr
    assert 'ERROR:' in files['print_lc'].read_text(encoding='utf-8')
    assert files['hostapd_conf'].read_text(encoding='utf-8') == 'existing=1\n'


@pytest.mark.parametrize('old_line,new_line', [
    ('wpa_passphrase=Pass[0]&123', 'wpa_passphrase=Pass0&123'),
    ('ssid=Box[0]&1', 'ssid=Box0&1'),
    ('ssid=Box[0]&1', 'ssid=Box[0]&1extra'),
])
def test_hostapd_check_requires_exact_literal_credentials(tmp_path, old_line, new_line):
    ssid = 'Box[0]&1'
    password = 'Pass[0]&123'
    setup_result, files = _run_dhcpcd(tmp_path, '_install_autohotspot_dhcpcd', ssid, password)
    assert setup_result.returncode == 0, files['print_lc'].read_text() + setup_result.stderr

    conf = files['hostapd_conf'].read_text(encoding='utf-8')
    assert old_line in conf
    files['hostapd_conf'].write_text(conf.replace(old_line, new_line, 1), encoding='utf-8')

    check_result, check_files = _run_dhcpcd(tmp_path, '_autohotspot_check_dhcpcd', ssid, password)
    assert check_result.returncode != 0
    for key in ('log', 'print_c', 'print_lc'):
        assert password not in check_files[key].read_text(encoding='utf-8')
