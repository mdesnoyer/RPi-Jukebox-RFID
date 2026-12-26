import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pulsectl
import pytest

import jukebox.plugs as plugin


def dummy_decorator(function):
    return function


plugin.initialize = dummy_decorator
plugin.finalize = dummy_decorator
plugin.atexit = dummy_decorator
plugin.tag = dummy_decorator

import components.volume as volume  # noqa: E402


@pytest.fixture
def monitor(monkeypatch):
    audio_monitor = volume.AudioMonitor.__new__(volume.AudioMonitor)
    audio_monitor._audio_server = MagicMock()
    audio_monitor._toggle_on_connect = False
    audio_monitor.last_event = [
        SimpleNamespace(facility='card', t='new', index=7),
    ]
    audio_monitor.on_connect_callbacks = MagicMock()
    monkeypatch.setattr(volume, 'volume_control', MagicMock(), raising=False)
    return audio_monitor


@pytest.mark.parametrize(
    ('driver', 'proplist', 'expected_name', 'is_bluetooth'),
    [
        (
            'PipeWire',
            {'device.api': 'bluez5', 'device.description': 'PipeWire Headset'},
            'PipeWire Headset',
            True,
        ),
        (
            'module-bluez5-device.c',
            {'device.bus': 'bluetooth', 'device.description': 'PulseAudio Headset'},
            'PulseAudio Headset',
            True,
        ),
        (
            'module-alsa-card.c',
            {'device.api': 'alsa', 'alsa.card_name': 'USB Audio'},
            'USB Audio',
            False,
        ),
    ],
)
def test_new_card_callback_uses_stable_bluetooth_properties(
        monitor, driver, proplist, expected_name, is_bluetooth):
    monitor._audio_server.card_list.return_value = [
        SimpleNamespace(index=7, driver=driver, proplist=proplist),
    ]

    monitor._handle_event()

    monitor.on_connect_callbacks._run_callbacks.assert_called_once_with(
        expected_name, is_bluetooth)


@pytest.mark.parametrize(
    ('proplist', 'should_switch'),
    [
        ({'device.api': 'bluez5', 'device.description': 'Headset'}, True),
        ({'device.api': 'alsa', 'alsa.card_name': 'USB Audio'}, False),
    ],
)
def test_toggle_on_connect_only_switches_for_bluetooth(
        monitor, proplist, should_switch):
    monitor._toggle_on_connect = True
    monitor._audio_server.card_list.return_value = [
        SimpleNamespace(index=7, driver='PipeWire', proplist=proplist),
    ]

    monitor._handle_event()

    if should_switch:
        volume.volume_control._set_output.assert_called_once_with(
            monitor._audio_server, 1)
    else:
        volume.volume_control._set_output.assert_not_called()


def test_unknown_card_index_does_not_run_callbacks(monitor):
    monitor._audio_server.card_list.return_value = [
        SimpleNamespace(index=3, driver='PipeWire', proplist={}),
    ]

    monitor._handle_event()

    monitor.on_connect_callbacks._run_callbacks.assert_not_called()


@pytest.mark.parametrize(
    ('proplist', 'toggle_on_connect', 'default_sink', 'should_switch'),
    [
        ({'device.api': 'bluez5'}, True, 'alsa_output.0', True),
        ({'device.bus': 'bluetooth'}, True, 'alsa_output.0', True),
        ({'device.api': 'bluez5'}, False, 'alsa_output.0', False),
        ({'device.api': 'bluez5'}, True, 'bluez_output.1', False),
        ({'device.api': 'alsa'}, True, 'alsa_output.0', False),
    ],
)
def test_new_sink_event_switches_for_bluetooth(
        monitor, proplist, toggle_on_connect, default_sink, should_switch):
    monitor._toggle_on_connect = toggle_on_connect
    monitor.last_event = [SimpleNamespace(facility='sink', t='new', index=11)]
    monitor._audio_server.sink_list.return_value = [
        SimpleNamespace(index=11, name='bluez_output.1', proplist=proplist),
    ]
    monitor._audio_server.server_info.return_value = SimpleNamespace(
        default_sink_name=default_sink,
    )

    monitor._handle_event()

    if should_switch:
        volume.volume_control._set_output.assert_called_once_with(
            monitor._audio_server, 1)
    else:
        volume.volume_control._set_output.assert_not_called()


def test_audio_monitor_does_not_deadlock_when_pulse_disconnects(monkeypatch):
    entered_listen = threading.Event()
    release_disconnect = threading.Event()
    reconnected = threading.Event()
    stop_second_listen = threading.Event()

    first_pulse = MagicMock()
    second_pulse = MagicMock()

    def first_listen(timeout=None):
        entered_listen.set()
        release_disconnect.wait(2)
        raise pulsectl.PulseDisconnected('pipewire-pulse restarted')

    def second_listen(timeout=None):
        reconnected.set()
        stop_second_listen.wait(2)
        stop_second_listen.clear()

    first_pulse.event_listen.side_effect = first_listen
    second_pulse.event_listen.side_effect = second_listen
    second_pulse.event_listen_stop.side_effect = stop_second_listen.set

    instances = iter([first_pulse, second_pulse])
    monkeypatch.setattr(volume.pulsectl, 'Pulse', lambda name: next(instances))

    mon = volume.AudioMonitor()
    mon._reconnect_delay = 0.01
    mon.start()
    assert entered_listen.wait(1)

    release_disconnect.set()
    # Wait for disconnect/reconnect; entering or stopping must not hang forever.
    assert reconnected.wait(1)

    with mon as pulse:
        assert pulse is second_pulse

    mon.stop()
    mon.join(1)
    assert not mon.is_alive()


def test_audio_monitor_enter_raises_instead_of_hanging_while_disconnected(monkeypatch):
    first_pulse = MagicMock()
    first_pulse.event_listen.side_effect = pulsectl.PulseDisconnected('down')

    def pulse_factory(name):
        if not hasattr(pulse_factory, 'called'):
            pulse_factory.called = True
            return first_pulse
        raise pulsectl.PulseError('still down')

    monkeypatch.setattr(volume.pulsectl, 'Pulse', pulse_factory)

    mon = volume.AudioMonitor()
    mon._reconnect_delay = 0.05
    mon.start()
    time.sleep(0.03)

    try:
        with pytest.raises(pulsectl.PulseDisconnected):
            with mon:
                pass
    finally:
        # Lock must have been released so stop() succeeds immediately.
        mon.stop()
        mon.join(1)
    assert not mon.is_alive()


class _FakeMonitorContext:
    def __init__(self, pulse):
        self.pulse = pulse

    def __enter__(self):
        return self.pulse

    def __exit__(self, *args):
        return False


def test_parse_config_retries_and_avoids_persisting_auto_null(monkeypatch):
    pulse = MagicMock()
    pulse.server_info.return_value = SimpleNamespace(default_sink_name='auto_null')
    pulse.sink_list.side_effect = [
        [SimpleNamespace(name='auto_null')],
        [SimpleNamespace(name='auto_null'), SimpleNamespace(name='alsa_output.0')],
    ]
    pulse.get_sink_by_name.side_effect = lambda name: SimpleNamespace(name=name)
    monkeypatch.setattr(volume, 'audio_monitor', _FakeMonitorContext(pulse), raising=False)
    monkeypatch.setattr(volume.time, 'sleep', lambda _: None)

    data = {'pulse': {'outputs': {'primary': {'alias': 'Speakers', 'volume_limit': 80}}}}
    writes = []
    monkeypatch.setattr(volume.cfg, 'getn', lambda *keys, default=None: (
        data['pulse']['outputs'].get(keys[2], {}).get(keys[3], default)
        if len(keys) == 4 else default
    ))
    monkeypatch.setattr(volume.cfg, 'setndefault', lambda *keys, value=None: (
        data['pulse']['outputs'].setdefault(keys[2], {}).setdefault(keys[3], value)
    ))
    monkeypatch.setattr(volume.cfg, 'setn', lambda *keys, value=None: writes.append((keys, value)))

    sinks = volume.parse_config(retries=3, retry_delay=0)
    assert sinks[0].pulse_sink_name == 'alsa_output.0'
    assert (('pulse', 'outputs', 'primary', 'pulse_sink_name'), 'alsa_output.0') in writes


def test_parse_config_never_saves_auto_null_and_preserves_volume_limit(monkeypatch):
    pulse = MagicMock()
    pulse.server_info.return_value = SimpleNamespace(default_sink_name='auto_null')
    pulse.sink_list.return_value = [SimpleNamespace(name='auto_null')]
    pulse.get_sink_by_name.side_effect = lambda name: SimpleNamespace(name=name)
    monkeypatch.setattr(volume, 'audio_monitor', _FakeMonitorContext(pulse), raising=False)
    monkeypatch.setattr(volume.time, 'sleep', lambda _: None)

    # First boot with only auto_null: do not persist auto_null.
    writes = []
    monkeypatch.setattr(volume.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(volume.cfg, 'setndefault', lambda *keys, value=None: value)
    monkeypatch.setattr(volume.cfg, 'setn', lambda *keys, value=None: writes.append((keys, value)))

    sinks = volume.parse_config(retries=2, retry_delay=0)
    assert sinks[0].pulse_sink_name == 'auto_null'
    assert writes == []

    # Configured primary missing: preserve configured volume_limit instead of resetting to 100.
    configured = {'alias': 'Speakers', 'volume_limit': 65, 'pulse_sink_name': 'alsa_output.missing'}
    monkeypatch.setattr(volume.cfg, 'getn', lambda *keys, default=None: (
        configured.get(keys[3], default) if len(keys) == 4 and keys[2] == 'primary' else default
    ))
    monkeypatch.setattr(volume.cfg, 'setndefault', lambda *keys, value=None: (
        configured.get(keys[3], value) if len(keys) == 4 and keys[2] == 'primary' else value
    ))

    sinks = volume.parse_config(retries=2, retry_delay=0)
    assert sinks[0].pulse_sink_name == 'alsa_output.missing'
    assert sinks[0].volume_limit == 65


def test_audio_monitor_reconnects_after_configure_events_disconnect(monkeypatch):
    reconnected = threading.Event()
    stop_second = threading.Event()
    first_pulse = MagicMock()
    first_pulse.event_mask_set.side_effect = pulsectl.PulseDisconnected('startup drop')
    second_pulse = MagicMock()

    def second_listen(timeout=None):
        reconnected.set()
        stop_second.wait(2)
        stop_second.clear()

    second_pulse.event_listen.side_effect = second_listen
    second_pulse.event_listen_stop.side_effect = stop_second.set

    instances = iter([first_pulse, second_pulse])
    monkeypatch.setattr(volume.pulsectl, 'Pulse', lambda name: next(instances))

    mon = volume.AudioMonitor()
    mon._reconnect_delay = 0.01
    mon.start()
    try:
        assert reconnected.wait(1), 'AudioMonitor exited instead of reconnecting'
        assert mon.is_alive() and not mon._exited
    finally:
        mon.stop()
        mon.join(1)
    assert not mon.is_alive()


def test_discover_sinks_retries_transient_disconnect(monkeypatch):
    pulse = MagicMock()
    pulse.server_info.side_effect = [
        pulsectl.PulseDisconnected('restarting'),
        SimpleNamespace(default_sink_name='alsa_output.0'),
    ]
    pulse.sink_list.return_value = [SimpleNamespace(name='alsa_output.0')]
    monkeypatch.setattr(volume, 'audio_monitor', _FakeMonitorContext(pulse), raising=False)
    monkeypatch.setattr(volume.time, 'sleep', lambda _: None)

    assert volume._discover_sinks(None, retries=3, retry_delay=0) == (
        'alsa_output.0',
        ['alsa_output.0'],
    )
    assert pulse.server_info.call_count == 2

    always_down = MagicMock()
    always_down.server_info.side_effect = pulsectl.PulseDisconnected('down')
    monkeypatch.setattr(volume, 'audio_monitor', _FakeMonitorContext(always_down), raising=False)
    assert volume._discover_sinks(None, retries=3, retry_delay=0) == (None, [])
    assert always_down.server_info.call_count == 3


def test_finalize_registers_volume_control_on_transient_disconnect(monkeypatch):
    ctrl = MagicMock()
    ctrl.set_output.side_effect = pulsectl.PulseDisconnected('restarting')
    registered = []
    monkeypatch.setattr(volume, 'volume_control', ctrl, raising=False)
    monkeypatch.setattr(volume.cfg, 'getn', lambda *keys, default=None: 40)
    monkeypatch.setattr(
        volume.plugin,
        'register',
        lambda obj, **kwargs: registered.append((obj, kwargs)),
    )

    volume.finalize()
    assert registered == [(ctrl, {'package': 'volume', 'name': 'ctrl', 'replace': True})]
