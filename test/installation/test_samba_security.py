import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]
HELPERS = ROOT / 'installation' / 'includes' / '02_helpers.sh'
FINISH = ROOT / 'installation' / 'includes' / '05_finish.sh'
SETUP_SAMBA = ROOT / 'installation' / 'routines' / 'setup_samba.sh'

HARNESS = r'''
source "$1"
source "$2"
source "$3"
log() { printf '%s\n' "$1" >> "$LOG_FILE"; }
print_c() { printf '%s\n' "$1" >> "$PRINT_C_FILE"; }
print_lc() { printf '%s\n' "$1" >> "$PRINT_LC_FILE"; }
exit_on_error() { printf 'ERROR: %s\n' "$1" >> "$PRINT_LC_FILE"; exit 1; }
run_with_log_frame() { "$1"; }
verify_apt_packages() { :; }
verify_files_chown() { :; }
hostname() { printf '%s\n' 'test-box'; }
sudo() {
    local arg
    for arg in "$@"; do
        if [[ "$arg" != "$REPO_ROOT" && "$arg" != "$REPO_ROOT"/* && "$arg" != "$WORK_DIR" && "$arg" != "$WORK_DIR"/* ]] \
           && [[ "$arg" == /etc/* || "$arg" == /usr/* ]]; then
            printf 'UNEXPECTED_SYSTEM_PATH: %s\n' "$arg" >&2
            exit 99
        fi
    done
    case "$1" in
        chmod|chown) return 0 ;;
        smbpasswd)
            shift
            printf '%s\n' "$*" > "$SMBPASSWD_ARGS"
            cat > "$SMBPASSWD_STDIN"
            return "${SMBPASSWD_RC:-0}"
            ;;
        pdbedit)
            printf '%s:1000:Test User\n' "${CURRENT_USER}"
            return 0
            ;;
        *) "$@" ;;
    esac
}
'''


def _run_samba(work_dir: Path, code: str, env=None, initial_conf: str = '[global]\n  workgroup = WORKGROUP\n'):
    work_dir.mkdir(parents=True, exist_ok=True)
    smb_conf = work_dir / 'smb.conf'
    smb_conf.write_text(initial_conf, encoding='utf-8')
    shared = work_dir / 'shared'
    shared.mkdir(exist_ok=True)
    files = {
        'smb_conf': smb_conf,
        'shared': shared,
        'log': work_dir / 'log.txt',
        'print_c': work_dir / 'print_c.txt',
        'print_lc': work_dir / 'print_lc.txt',
        'smbpasswd_args': work_dir / 'smbpasswd_args.txt',
        'smbpasswd_stdin': work_dir / 'smbpasswd_stdin.txt',
        'gen_state': work_dir / 'generated_state.txt',
        'fin_msg': work_dir / 'fin_message.txt',
    }
    for key in ('log', 'print_c', 'print_lc'):
        files[key].write_text('', encoding='utf-8')

    environment = {
        k: v for k, v in os.environ.items()
        if k not in ('SMB_PASSWORD', 'GENERATED_SMB_PASSWORD', 'AUDIOFOLDERS_PATH')
    }
    environment.update({
        'LC_ALL': 'C',
        'REPO_ROOT': str(ROOT),
        'WORK_DIR': str(work_dir),
        'CURRENT_USER': 'pi_test',
        'CURRENT_IP_ADDRESS': '127.0.0.1',
        'ENABLE_AUTOHOTSPOT': 'false',
        'ENABLE_SAMBA': 'true',
        'FIN_MESSAGE': '',
        'ANSWER_FILE': str(work_dir / 'answers.conf'),
        'SHARED_PATH': str(shared),
        'SMB_CONF_PATH': str(smb_conf),
        'LOG_FILE': str(files['log']),
        'PRINT_C_FILE': str(files['print_c']),
        'PRINT_LC_FILE': str(files['print_lc']),
        'SMBPASSWD_ARGS': str(files['smbpasswd_args']),
        'SMBPASSWD_STDIN': str(files['smbpasswd_stdin']),
        'GEN_STATE_FILE': str(files['gen_state']),
        'FIN_MSG_FILE': str(files['fin_msg']),
    })
    if env:
        environment.update(env)

    prelude = 'SMB_CONF="$SMB_CONF_PATH"\n'
    result = subprocess.run(
        ['bash', '-c', HARNESS + prelude + code, 'test-samba', str(HELPERS), str(FINISH), str(SETUP_SAMBA)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )
    return result, files


def _read_smbpasswd_lines(files):
    assert files['smbpasswd_stdin'].exists(), 'smbpasswd was not called'
    return files['smbpasswd_stdin'].read_text(encoding='utf-8').splitlines()


def test_samba_exports_only_audiofolders_with_restricted_masks(tmp_path):
    result, files = _run_samba(tmp_path, '_run_setup_samba')

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    conf = files['smb_conf'].read_text(encoding='utf-8')
    lines = [line.strip() for line in conf.splitlines()]
    assert f"path={files['shared'] / 'audiofolders'}" in lines
    assert f"path={files['shared']}" not in lines
    assert 'create mask=0660' in lines
    assert 'directory mask=0770' in lines
    assert '0777' not in conf


def test_samba_respects_audiofolders_path_override(tmp_path):
    custom_audio = tmp_path / 'custom_audio'
    result, files = _run_samba(
        tmp_path,
        '_run_setup_samba',
        env={'AUDIOFOLDERS_PATH': str(custom_audio)},
    )

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    lines = [line.strip() for line in files['smb_conf'].read_text(encoding='utf-8').splitlines()]
    assert f'path={custom_audio}' in lines


def test_samba_generates_random_password_and_prints_console_only(tmp_path):
    code = '''
_run_setup_samba
printf '%s' "${FIN_MESSAGE}" > "$FIN_MSG_FILE"
if [[ -n "${GENERATED_SMB_PASSWORD+x}" ]]; then
    printf 'SET:%s' "${GENERATED_SMB_PASSWORD}" > "$GEN_STATE_FILE"
else
    printf 'UNSET' > "$GEN_STATE_FILE"
fi
finish
'''
    result, files = _run_samba(tmp_path, code)

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    assert files['smbpasswd_args'].read_text(encoding='utf-8').strip() == '-s -a pi_test'
    pw_lines = _read_smbpasswd_lines(files)
    assert len(pw_lines) == 2
    assert pw_lines[0] == pw_lines[1]
    password = pw_lines[0]
    assert password != ''
    assert password != 'raspberry'
    assert len(password) >= 20
    assert files['gen_state'].read_text(encoding='utf-8') == f'SET:{password}'

    for key in ('log', 'print_lc', 'fin_msg'):
        assert password not in files[key].read_text(encoding='utf-8')
    assert password not in result.stdout
    assert password not in result.stderr

    console = files['print_c'].read_text(encoding='utf-8')
    assert 'pi_test' in console
    assert password in console


def test_samba_uses_supplied_password_without_setting_generated(tmp_path):
    supplied = 'Custom-Test-Pass-42'
    code = '''
GENERATED_SMB_PASSWORD="stale-value"
_run_setup_samba
printf '%s' "${FIN_MESSAGE}" > "$FIN_MSG_FILE"
if [[ -n "${GENERATED_SMB_PASSWORD+x}" ]]; then
    printf 'SET:%s' "${GENERATED_SMB_PASSWORD}" > "$GEN_STATE_FILE"
else
    printf 'UNSET' > "$GEN_STATE_FILE"
fi
finish
'''
    result, files = _run_samba(tmp_path, code, env={'SMB_PASSWORD': supplied})

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    assert _read_smbpasswd_lines(files) == [supplied, supplied]
    assert files['gen_state'].read_text(encoding='utf-8') == 'UNSET'

    for key in ('log', 'print_lc', 'print_c', 'fin_msg'):
        content = files[key].read_text(encoding='utf-8')
        assert supplied not in content
        assert 'stale-value' not in content
    assert supplied not in result.stdout
    assert supplied not in result.stderr


def test_samba_generates_distinct_passwords_across_runs(tmp_path):
    res1, files1 = _run_samba(tmp_path / 'run1', '_run_setup_samba')
    res2, files2 = _run_samba(tmp_path / 'run2', '_run_setup_samba')

    assert res1.returncode == 0, files1['print_lc'].read_text() + res1.stderr
    assert res2.returncode == 0, files2['print_lc'].read_text() + res2.stderr
    pw1 = _read_smbpasswd_lines(files1)[0]
    pw2 = _read_smbpasswd_lines(files2)[0]
    assert pw1 != pw2
    assert 'raspberry' not in (pw1, pw2)


@pytest.mark.parametrize('setup_failure,env,expect_smbpasswd', [
    ('', {'SMBPASSWD_RC': '1'}, True),
    ('python3() { return 1; }\n', {}, False),
    ('python3() { return 0; }\n', {}, False),
])
def test_samba_fails_cleanly_when_password_setup_fails(tmp_path, setup_failure, env, expect_smbpasswd):
    result, files = _run_samba(tmp_path, setup_failure + '_samba_set_user', env=env)

    assert result.returncode != 0
    assert 'ERROR:' in files['print_lc'].read_text(encoding='utf-8')
    assert '## Jukebox Samba Config' not in files['smb_conf'].read_text(encoding='utf-8')
    assert files['smbpasswd_stdin'].exists() is expect_smbpasswd


@pytest.mark.parametrize('path_suffix,create_mask,dir_mask', [
    ('', '0660', '0770'),
    ('/audiofolders', '0777', '0770'),
    ('/audiofolders', '0660', '0777'),
])
def test_samba_check_rejects_broad_path_or_permissive_masks(tmp_path, path_suffix, create_mask, dir_mask):
    shared = tmp_path / 'shared'
    conf = (
        '## Jukebox Samba Config\n'
        '[phoniebox]\n'
        f'  path={shared}{path_suffix}\n'
        f'  create mask={create_mask}\n'
        f'  directory mask={dir_mask}\n'
    )
    result, _ = _run_samba(tmp_path, '_samba_check', initial_conf=conf)

    assert result.returncode != 0


def test_samba_skips_when_already_configured(tmp_path):
    code = '''
_samba_set_user
if [[ -n "${GENERATED_SMB_PASSWORD+x}" ]]; then
    printf 'SET' > "$GEN_STATE_FILE"
else
    printf 'UNSET' > "$GEN_STATE_FILE"
fi
'''
    result, files = _run_samba(
        tmp_path,
        code,
        initial_conf='## Jukebox Samba Config\n[phoniebox]\n',
    )

    assert result.returncode == 0, files['print_lc'].read_text() + result.stderr
    assert not files['smbpasswd_stdin'].exists()
    assert files['gen_state'].read_text(encoding='utf-8') == 'UNSET'
