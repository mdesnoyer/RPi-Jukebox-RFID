import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[2]
ROUTINE = ROOT / 'installation' / 'routines' / 'setup_jukebox_webapp.sh'

HARNESS = r'''
source "$1"
log() { :; }
print_c() { :; }
print_lc() { :; }
exit_on_error() { printf 'ERROR: %s\n' "$1"; exit 1; }
sudo() {
    if [[ "$1" == "chmod" || "$1" == "systemctl" ]]; then
        return 0
    fi
    "$@"
}
hostname() { printf '%s\n' "${TEST_HOSTNAME}"; }
'''


def _run_nginx_setup(tmp_path, fake_hostname):
    nginx_conf = tmp_path / 'default'
    nginx_conf.write_text('server {}\n')
    home_dir = tmp_path / 'home'
    home_dir.mkdir()
    code = f'''
INSTALLATION_PATH="{ROOT}"
HOME_PATH="{home_dir}"
WEBAPP_NGINX_SITE_DEFAULT_CONF="{nginx_conf}"
_jukebox_webapp_register_as_system_service_with_nginx
'''
    result = subprocess.run(
        ['bash', '-c', HARNESS + code, 'test-nginx', str(ROUTINE)],
        capture_output=True,
        text=True,
        env={**os.environ, 'TEST_HOSTNAME': fake_hostname},
        check=False,
    )
    return result, nginx_conf


def test_nginx_setup_substitutes_allowed_server_names_and_rejects_unknown_hosts(tmp_path):
    result, nginx_conf = _run_nginx_setup(tmp_path, 'phoniebox')

    assert result.returncode == 0, result.stdout + result.stderr
    rendered = nginx_conf.read_text()
    assert '%%ALLOWED_SERVER_NAMES%%' not in rendered
    assert '%%INSTALLATION_PATH%%' not in rendered
    assert 'return 421;' in rendered
    assert rendered.count('listen 80 default_server;') == 1
    assert rendered.count('listen [::]:80 default_server;') == 1
    assert 'listen 80;' in rendered
    assert 'listen [::]:80;' in rendered
    assert 'phoniebox phoniebox.local' in rendered
    assert '"~^(?:[0-9]{1,3}\\.){3}[0-9]{1,3}$"' in rendered


def test_nginx_setup_does_not_duplicate_local_suffix(tmp_path):
    result, nginx_conf = _run_nginx_setup(tmp_path, 'my-box.local')

    assert result.returncode == 0, result.stdout + result.stderr
    rendered = nginx_conf.read_text()
    assert 'my-box.local' in rendered
    assert 'my-box.local.local' not in rendered


def test_nginx_setup_sanitizes_hostname_and_handles_empty(tmp_path):
    result, nginx_conf = _run_nginx_setup(tmp_path, 'bad;host|name')
    assert result.returncode == 0, result.stdout + result.stderr
    rendered = nginx_conf.read_text()
    assert 'badhostname badhostname.local' in rendered

    empty_dir = tmp_path / 'empty'
    empty_dir.mkdir()
    result_empty, empty_conf = _run_nginx_setup(empty_dir, '')
    assert result_empty.returncode == 0, result_empty.stdout + result_empty.stderr
    assert '%%ALLOWED_SERVER_NAMES%%' not in empty_conf.read_text()
