import logging
from types import SimpleNamespace
from unittest.mock import Mock, call, sentinel

import pytest

from components.player.backends.mpd import PlayerMPD
from components.player.coordinator import PlayerCoordinator
from components.player.playcontentcallback import PlayCardState, PlayContentCallbacks
from components.rpc_command_alias import cmd_alias_definitions


def backend_with(**methods):
    defaults = {
        'stop': Mock(),
        'exit': Mock(),
    }
    defaults.update(methods)
    return SimpleNamespace(**defaults)


def test_registers_and_selects_first_backend():
    coordinator = PlayerCoordinator()
    mpd_backend = backend_with()
    other_backend = backend_with()

    coordinator.register_backend('mpd', mpd_backend)
    coordinator.register_backend('other', other_backend)

    assert coordinator.list_backends() == ['mpd', 'other']
    assert coordinator.get_active_backend() == 'mpd'
    assert coordinator.get_default_backend() == 'mpd'
    mpd_backend.stop.assert_not_called()


def test_rejects_invalid_backend_registrations():
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend_with())

    with pytest.raises(ValueError, match="must not be empty"):
        coordinator.register_backend('', backend_with())
    with pytest.raises(ValueError, match="already registered"):
        coordinator.register_backend('mpd', backend_with())


@pytest.mark.parametrize(
    ('coordinator_method', 'call_args', 'backend_args'),
    [
        ('get_player_type_and_version', (), ()),
        ('update', (), ()),
        ('update_wait', (), ()),
        ('play', (), ()),
        ('play', (3,), (3,)),
        ('stop', (), ()),
        ('pause', (), (1,)),
        ('pause', (0,), (0,)),
        ('prev', (), ()),
        ('next', (), ()),
        ('seek', (23,), (23,)),
        ('rewind', (), ()),
        ('replay', (), ()),
        ('toggle', (), ()),
        ('replay_if_stopped', (), ()),
        ('shuffle', (), ('toggle',)),
        ('shuffle', ('enable',), ('enable',)),
        ('repeat', (), ('toggle',)),
        ('repeat', ('disable',), ('disable',)),
        ('get_current_song', ('title',), ('title',)),
        ('map_filename_to_playlist_pos', ('song.mp3',), ('song.mp3',)),
        ('remove', (), ()),
        ('move', (), ()),
        ('play_single', ('album/song.mp3',), ('album/song.mp3',)),
        ('resume', (), ()),
        ('get_single_coverart', ('album/song.mp3',), ('album/song.mp3',)),
        ('get_album_coverart', ('Artist', 'Album'), ('Artist', 'Album')),
        ('flush_coverart_cache', (), ()),
        ('get_folder_content', ('album',), ('album',)),
        ('play_folder', ('album',), ('album', False)),
        ('play_folder', ('album', True), ('album', True)),
        ('play_album', ('Artist', 'Album'), ('Artist', 'Album')),
        ('queue_load', ('album',), ('album',)),
        ('playerstatus', (), ()),
        ('playlistinfo', (), ()),
        ('list_all_dirs', (), ()),
        ('list_albums', (), ()),
        ('list_songs_by_artist_and_album', ('Artist', 'Album'), ('Artist', 'Album')),
        ('get_song_by_url', ('album/song.mp3',), ('album/song.mp3',)),
        ('get_volume', (), ()),
        ('set_volume', (42,), (42,)),
    ],
)
def test_delegates_existing_player_contract(
        coordinator_method, call_args, backend_args):
    backend_method = Mock(return_value=sentinel.result)
    backend = backend_with(**{coordinator_method: backend_method})
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend)

    result = getattr(coordinator, coordinator_method)(*call_args)

    assert result is sentinel.result
    backend_method.assert_called_once_with(*backend_args)


def test_play_forwards_the_first_playlist_position():
    # Position 0 is a valid position and must not be mistaken for an omitted argument,
    # which would silently turn 'play the first track' into 'resume where we are'
    backend_play = Mock(return_value=sentinel.result)
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend_with(play=backend_play))

    coordinator.play(0)

    backend_play.assert_called_once_with(0)


def test_switch_stops_old_backend_before_new_content_starts():
    events = []
    mpd_backend = backend_with(stop=Mock(side_effect=lambda: events.append('mpd.stop')))
    streaming_backend = backend_with(
        play_single=Mock(side_effect=lambda content: events.append(f'play:{content}'))
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', mpd_backend)
    coordinator.register_backend('streaming', streaming_backend)

    coordinator.play_single('service:track:123', provider='streaming')

    assert events == ['mpd.stop', 'play:service:track:123']
    assert coordinator.get_active_backend() == 'streaming'


def test_switch_updates_optional_backend_activation_state():
    local_backend = backend_with(set_active=Mock())
    streaming_backend = backend_with(set_active=Mock())
    coordinator = PlayerCoordinator()

    coordinator.register_backend('local', local_backend)
    coordinator.register_backend('streaming', streaming_backend)
    coordinator.select_backend('streaming')

    local_backend.set_active.assert_has_calls([call(True), call(False)])
    streaming_backend.set_active.assert_called_once_with(True)


def test_provider_qualified_content_selects_matching_backend():
    events = []
    local_backend = backend_with(
        stop=Mock(side_effect=lambda: events.append('local.stop')),
    )
    streaming_backend = backend_with(
        play_album=Mock(
            side_effect=lambda artist, album, uri: events.append(f'play:{uri}')
        ),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('local', local_backend)
    coordinator.register_backend('streaming', streaming_backend)

    coordinator.play_album(
        'Artist',
        'Album',
        content_uri='service:album:123',
        provider='streaming',
    )

    assert events == ['local.stop', 'play:service:album:123']
    assert coordinator.get_active_backend() == 'streaming'


def test_unqualified_content_switches_back_to_default_backend():
    local_backend = backend_with(play_single=Mock())
    streaming_backend = backend_with()
    coordinator = PlayerCoordinator()
    coordinator.register_backend('local', local_backend)
    coordinator.register_backend('streaming', streaming_backend)
    coordinator.select_backend('streaming')

    coordinator.play_single('Stories/Chapter 1: Arrival.mp3')

    streaming_backend.stop.assert_called_once_with()
    local_backend.play_single.assert_called_once_with(
        'Stories/Chapter 1: Arrival.mp3'
    )
    assert coordinator.get_active_backend() == 'local'


def test_selecting_active_backend_does_not_stop_it():
    backend = backend_with()
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend)

    assert coordinator.select_backend('mpd') == 'mpd'

    backend.stop.assert_not_called()


def test_unknown_backend_and_unsupported_operation_errors_are_clear():
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend_with())

    with pytest.raises(KeyError, match="Unknown player backend 'missing'"):
        coordinator.select_backend('missing')
    with pytest.raises(NotImplementedError, match="does not support 'play'"):
        coordinator.play()


def test_plain_folder_content_routes_to_mpd_backend():
    play_folder = Mock(return_value=sentinel.playback)
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', backend_with(play_folder=play_folder))

    result = coordinator.play_folder('stories/chapter-one')

    assert result is sentinel.playback
    play_folder.assert_called_once_with('stories/chapter-one', False)


def test_folder_content_switches_back_to_default_backend():
    local_backend = backend_with(play_folder=Mock())
    streaming_backend = backend_with()
    coordinator = PlayerCoordinator()
    coordinator.register_backend('local', local_backend)
    coordinator.register_backend('streaming', streaming_backend)
    coordinator.select_backend('streaming')

    coordinator.play_folder('stories')

    streaming_backend.stop.assert_called_once_with()
    local_backend.play_folder.assert_called_once_with('stories', False)
    assert coordinator.get_active_backend() == 'local'


@pytest.mark.parametrize(
    ('is_second_swipe', 'expected_state', 'expected_action'),
    [
        (False, PlayCardState.firstSwipe, 'play_folder'),
        (True, PlayCardState.secondSwipe, 'second_swipe'),
    ],
)
def test_play_card_callbacks_run_before_backend_action(
        is_second_swipe, expected_state, expected_action):
    events = []
    callbacks = PlayContentCallbacks('test_callbacks', logging.getLogger(__name__))
    callbacks.register(
        lambda content, state: events.append(call('callback', content, state))
    )
    backend = backend_with(
        is_second_swipe=Mock(return_value=is_second_swipe),
        play_folder=Mock(
            side_effect=lambda content, recursive: events.append(call('play_folder'))
        ),
        play_second_swipe=Mock(
            side_effect=lambda: events.append(call('second_swipe'))
        ),
    )
    coordinator = PlayerCoordinator(callbacks)
    coordinator.register_backend('mpd', backend)

    coordinator.play_card('stories', recursive=True)

    assert events == [
        call('callback', 'stories', expected_state),
        call(expected_action),
    ]
    backend.is_second_swipe.assert_called_once_with('stories')
    if is_second_swipe:
        backend.play_folder.assert_not_called()
        backend.play_second_swipe.assert_called_once_with()
    else:
        backend.play_folder.assert_called_once_with('stories', True)
        backend.play_second_swipe.assert_not_called()


def test_play_card_preserves_empty_mpd_return_value():
    backend = PlayerMPD.__new__(PlayerMPD)
    backend.second_swipe_action = Mock(return_value=sentinel.result)

    assert backend.play_second_swipe() is None
    backend.second_swipe_action.assert_called_once_with()


def test_playerstatus_is_returned_without_translation():
    player_status = {
        'state': 'play',
        'songid': '4',
        'title': 'Story',
        'artist': 'Reader',
        'album': 'Collection',
        'file': 'stories/story.mp3',
        'elapsed': '12.5',
        'duration': '60.0',
        'random': '0',
        'repeat': '0',
        'single': '0',
    }
    coordinator = PlayerCoordinator()
    coordinator.register_backend(
        'mpd', backend_with(playerstatus=Mock(return_value=player_status))
    )

    assert coordinator.playerstatus() is player_status


def test_library_sources_and_items_are_provider_aware():
    local = backend_with(
        library_source=Mock(return_value={
            'id': 'local',
            'label': 'Local',
            'views': [],
        }),
        list_library_items=Mock(return_value=[{'provider': 'local'}]),
    )
    streaming = backend_with(
        library_source=Mock(return_value={
            'id': 'streaming',
            'label': 'Streaming',
            'views': [],
        }),
        list_library_items=Mock(return_value=[{'provider': 'streaming'}]),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('local', local)
    coordinator.register_backend('streaming', streaming)

    assert [source['id'] for source in coordinator.list_library_sources()] == [
        'local',
        'streaming',
    ]
    assert coordinator.list_library_items(content_types=['album']) == [
        {'provider': 'local'},
        {'provider': 'streaming'},
    ]
    assert coordinator.list_library_items(
        provider='streaming',
        content_types=['playlist'],
    ) == [{'provider': 'streaming'}]
    local.list_library_items.assert_called_once_with(['album'])
    streaming.list_library_items.assert_has_calls([
        call(['album']),
        call(['playlist']),
    ])


def test_combined_catalog_ignores_unavailable_optional_backend():
    local = backend_with(
        list_library_items=Mock(return_value=[{'provider': 'local'}]),
    )
    unavailable = backend_with(
        list_library_items=Mock(side_effect=RuntimeError('offline')),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('local', local)
    coordinator.register_backend('unavailable', unavailable)

    assert coordinator.list_library_items() == [{'provider': 'local'}]

    with pytest.raises(RuntimeError, match='offline'):
        coordinator.list_library_items(provider='unavailable')


def test_existing_rpc_aliases_still_target_player_ctrl():
    expected_methods = {
        'play_card': 'play_card',
        'play_album': 'play_album',
        'play_single': 'play_single',
        'play_folder': 'play_folder',
        'play': 'play',
        'pause': 'pause',
        'next_song': 'next',
        'prev_song': 'prev',
        'toggle': 'toggle',
        'shuffle': 'shuffle',
        'repeat': 'repeat',
        'flush_coverart_cache': 'flush_coverart_cache',
    }

    for alias, method in expected_methods.items():
        definition = cmd_alias_definitions[alias]
        assert definition['package'] == 'player'
        assert definition['plugin'] == 'ctrl'
        assert definition['method'] == method


def test_exit_closes_all_backends_in_reverse_registration_order():
    first = backend_with(exit=Mock(return_value=sentinel.first))
    second = backend_with(exit=Mock(return_value=sentinel.second))
    coordinator = PlayerCoordinator()
    coordinator.register_backend('first', first)
    coordinator.register_backend('second', second)

    assert coordinator.exit() == [sentinel.second, sentinel.first]


def test_failed_prepare_playback_keeps_previous_backend_playing():
    local = backend_with(set_active=Mock())
    streaming = backend_with(
        set_active=Mock(),
        prepare_playback=Mock(side_effect=RuntimeError('device unavailable')),
        play_album=Mock(),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    coordinator.register_backend('spotify', streaming)

    with pytest.raises(RuntimeError, match='device unavailable'):
        coordinator.play_album('Artist', 'Album', content_uri='spotify:album:1', provider='spotify')

    local.stop.assert_not_called()
    streaming.play_album.assert_not_called()
    assert coordinator.get_active_backend() == 'mpd'


def test_failed_play_after_switch_restores_previous_active_backend():
    local = backend_with(set_active=Mock())
    streaming = backend_with(
        set_active=Mock(),
        play_single=Mock(side_effect=RuntimeError('play failed')),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    coordinator.register_backend('spotify', streaming)

    with pytest.raises(RuntimeError, match='play failed'):
        coordinator.play_single('spotify:track:1', provider='spotify')

    assert coordinator.get_active_backend() == 'mpd'
    assert local.set_active.call_args_list[-1] == call(True)
    assert streaming.set_active.call_args_list[-1] == call(False)


def test_play_folder_and_play_album_support_second_swipe_and_callbacks(monkeypatch):
    import components.player.coordinator as coordinator_mod

    monkeypatch.setattr(
        coordinator_mod.cfg,
        'getn',
        lambda *keys, default=None: 'toggle' if keys == ('playermpd', 'second_swipe_action', 'alias') else default,
    )
    events = []
    callbacks = PlayContentCallbacks('test_callbacks', logging.getLogger(__name__))
    callbacks.register(lambda content, state: events.append((content, state)))

    last_folder = {'name': None}

    def start_local_folder(folder, recursive=False):
        last_folder['name'] = folder

    local = backend_with(
        is_second_swipe=Mock(side_effect=lambda folder: last_folder['name'] == folder),
        play_folder=Mock(side_effect=start_local_folder),
        play_second_swipe=Mock(),
        toggle=Mock(),
    )
    spotify = backend_with(
        play_album=Mock(),
        play_single=Mock(),
        toggle=Mock(),
    )
    coordinator = PlayerCoordinator(callbacks)
    coordinator.register_backend('mpd', local)
    coordinator.register_backend('spotify', spotify)

    coordinator.play_folder('stories', recursive=True)
    coordinator.play_folder('stories', recursive=True)
    assert local.play_folder.call_count == 1
    assert local.play_second_swipe.call_count == 1
    assert events == [
        ('stories', PlayCardState.firstSwipe),
        ('stories', PlayCardState.secondSwipe),
    ]

    # When the backend reports the playlist changed externally, do not run second-swipe.
    last_folder['name'] = None
    coordinator.play_card('stories')
    assert local.play_folder.call_count == 2
    assert local.play_second_swipe.call_count == 1

    coordinator.play_album('Artist', 'Album', content_uri='spotify:album:123', provider='spotify')
    coordinator.play_album('Artist', 'Album', content_uri='spotify:album:123', provider='spotify')
    assert spotify.play_album.call_count == 1
    assert spotify.toggle.call_count == 1

    # play_card also routes Spotify URIs to the Spotify backend.
    coordinator.play_card('spotify:playlist:456')
    spotify.play_album.assert_called_with('', '', 'spotify:playlist:456')


@pytest.mark.parametrize(
    ('alias', 'expected_method'),
    [
        ('toggle', 'toggle'),
        ('play', 'play'),
        ('skip', 'next'),
        ('rewind', 'rewind'),
        ('replay', 'replay'),
        ('replay_if_stopped', 'replay_if_stopped'),
        ('none', 'play_album'),
    ],
)
def test_second_swipe_matches_all_mpd_aliases(monkeypatch, alias, expected_method):
    import components.player.coordinator as coordinator_mod

    monkeypatch.setattr(
        coordinator_mod.cfg,
        'getn',
        lambda *keys, default=None: alias if keys == ('playermpd', 'second_swipe_action', 'alias') else default,
    )
    calls = []
    spotify = backend_with(
        play_album=Mock(side_effect=lambda *a: calls.append('play_album')),
        toggle=Mock(side_effect=lambda: calls.append('toggle')),
        play=Mock(side_effect=lambda: calls.append('play')),
        next=Mock(side_effect=lambda: calls.append('next')),
        rewind=Mock(side_effect=lambda: calls.append('rewind')),
        replay=Mock(side_effect=lambda: calls.append('replay')),
        replay_if_stopped=Mock(side_effect=lambda: calls.append('replay_if_stopped')),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('spotify', spotify, make_active=True)

    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    assert calls == ['play_album', expected_method]


def test_second_swipe_supports_custom_rpc_action(monkeypatch):
    import components.player.coordinator as coordinator_mod

    action_cfg = {
        'alias': 'custom',
        'package': 'volume',
        'plugin': 'ctrl',
        'method': 'mute',
        'args': [1],
        'kwargs': {'toggle': True},
    }

    def fake_getn(*keys, default=None):
        if keys == ('playermpd', 'second_swipe_action', 'alias'):
            return 'custom'
        if keys == ('playermpd', 'second_swipe_action'):
            return action_cfg
        return default

    called = []
    monkeypatch.setattr(coordinator_mod.cfg, 'getn', fake_getn)
    monkeypatch.setattr(
        coordinator_mod.plugs,
        'call_ignore_errors',
        lambda pkg, plugin, method, *, args=(), kwargs=None: called.append((pkg, plugin, method, args, kwargs)),
    )
    spotify = backend_with(play_album=Mock())
    coordinator = PlayerCoordinator()
    coordinator.register_backend('spotify', spotify, make_active=True)

    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    assert spotify.play_album.call_count == 1
    assert called == [('volume', 'ctrl', 'mute', [1], {'toggle': True})]


def test_second_swipe_resets_after_backend_loses_last_playback_or_clear(monkeypatch):
    import components.player.coordinator as coordinator_mod

    monkeypatch.setattr(
        coordinator_mod.cfg,
        'getn',
        lambda *keys, default=None: 'replay_if_stopped'
        if keys == ('playermpd', 'second_swipe_action', 'alias')
        else default,
    )
    has_last = {'value': True}
    spotify = backend_with(
        play_album=Mock(),
        replay_if_stopped=Mock(),
        has_last_playback=lambda: has_last['value'],
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('spotify', spotify, make_active=True)

    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    has_last['value'] = False
    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    assert spotify.play_album.call_count == 2
    assert spotify.replay_if_stopped.call_count == 0

    has_last['value'] = True
    coordinator.clear_last_played('mpd')
    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    assert spotify.replay_if_stopped.call_count == 1

    coordinator.clear_last_played('spotify')
    coordinator.play_album('A', 'B', content_uri='spotify:album:1', provider='spotify')
    assert spotify.play_album.call_count == 3
