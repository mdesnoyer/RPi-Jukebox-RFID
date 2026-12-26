import importlib
import sys
import warnings
from unittest.mock import MagicMock

import jukebox.plugs as plugin


def test_mqtt_initialize_passes_callback_api_version_v2(monkeypatch):
    monkeypatch.setattr(plugin, 'initialize', lambda func: func)
    monkeypatch.setattr(plugin, 'atexit', lambda func: func)
    sys.modules.pop('components.mqtt', None)
    mqtt_mod = importlib.import_module('components.mqtt')
    try:
        monkeypatch.setattr(mqtt_mod, 'mqtt_enabled', True)
        connect_mock = MagicMock()
        loop_start_mock = MagicMock()
        captured_kwargs = []
        real_client = mqtt_mod.paho_mqtt.Client

        def build_client(*args, **kwargs):
            captured_kwargs.append(kwargs)
            client = real_client(*args, **kwargs)
            client.connect = connect_mock
            client.loop_start = loop_start_mock
            return client

        monkeypatch.setattr(mqtt_mod.paho_mqtt, 'Client', build_client)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            mqtt_mod.initialize()
        assert captured_kwargs[0].get('callback_api_version') == mqtt_mod.paho_mqtt.CallbackAPIVersion.VERSION2
        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
        connect_mock.assert_called_once()
        loop_start_mock.assert_called_once()

        # Verify on_connect accepts the 5-argument VERSION2 signature without raising.
        monkeypatch.setattr(mqtt_mod, 'MQTT', MagicMock())
        mqtt_mod.on_connect(MagicMock(), None, {}, 0, None)
    finally:
        sys.modules.pop('components.mqtt', None)
