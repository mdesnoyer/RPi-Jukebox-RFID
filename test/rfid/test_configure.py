import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import components.rfid.configure as rfid_configure


@pytest.fixture
def no_prompts(monkeypatch):
    prompts = []

    def prompt(name, answer):
        def ask(*args, **kwargs):
            prompts.append(name)
            return answer
        return ask

    monkeypatch.setattr(rfid_configure.pyil, 'input_int', prompt('input_int', 0))
    monkeypatch.setattr(rfid_configure.pyil, 'input_yesno', prompt('input_yesno', False))
    return prompts


def test_preselected_reader_is_configured_without_the_reader_list(monkeypatch, no_prompts):
    installed = []
    monkeypatch.setattr(rfid_configure, 'reader_install_dependencies',
                        lambda path, mode: installed.append((path, mode)))
    monkeypatch.setattr(rfid_configure, 'reader_load_module',
                        lambda name: SimpleNamespace(__name__=name, __file__=f'{name}.py', ReaderClass=object))

    config = rfid_configure.query_user_for_reader(dependency_install='auto', reader='generic_usb')

    assert no_prompts == []
    readers = config['rfid']['readers']
    assert list(readers) == ['read_00']
    assert readers['read_00']['module'] == 'generic_usb'
    assert installed == [(installed[0][0], 'auto')]
    assert installed[0][0].endswith('/generic_usb')


@pytest.mark.parametrize('reader', ['no_such_reader', rfid_configure.NO_RFID_READER])
def test_unknown_preselected_reader_is_rejected(reader, no_prompts):
    with pytest.raises(rfid_configure.UnknownReaderError, match='rc522_spi'):
        rfid_configure.query_user_for_reader(reader=reader)
    assert no_prompts == []


HARDWARE_DIR = Path(__file__).parents[2] / 'src/jukebox/components/rfid/hardware'


@pytest.mark.parametrize('reader', ['mfrc522_i2c', 'pn532_i2c_py532'])
def test_i2c_setup_scripts_are_executable_and_valid_bash(reader):
    script = HARDWARE_DIR / reader / 'setup.inc.sh'
    assert os.stat(script).st_mode & stat.S_IXUSR
    subprocess.run(['bash', '-n', str(script)], check=True)


def test_rdm6300_serial_setup_script_syntax_and_uart_config():
    script = HARDWARE_DIR / 'rdm6300_serial' / 'setup.inc.sh'
    subprocess.run(['bash', '-n', str(script)], check=True)
    text = script.read_text(encoding='utf-8')
    assert 'do_serial_hw 0' in text
    assert 'do_serial_hw 1' not in text
    assert 'do_serial_cons 1' in text
    assert '/boot/config.txt' not in text
    assert 'get_boot_config_path' in text or '/boot/firmware/config.txt' in text


def test_reader_install_dependencies_runs_setup_with_bash_and_raises_on_failure(tmp_path):
    script = tmp_path / 'setup.inc.sh'
    # Non-executable script should still run via bash and report non-zero exits.
    script.write_text('#!/usr/bin/env bash\nexit 0\n', encoding='utf-8')
    script.chmod(0o644)
    rfid_configure.reader_install_dependencies(str(tmp_path), 'auto')

    script.write_text('#!/usr/bin/env bash\nexit 2\n', encoding='utf-8')
    with pytest.raises(subprocess.CalledProcessError):
        rfid_configure.reader_install_dependencies(str(tmp_path), 'auto')
