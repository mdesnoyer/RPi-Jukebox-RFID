import logging
import threading
from typing import Any, Dict, Optional

import jukebox.plugs as plugs

from .playcontentcallback import PlayCardState, PlayContentCallbacks


logger = logging.getLogger('jb.player')


class PlayerCoordinator:
    """Provider-neutral facade for playback and content backends."""

    STOP_ON_SWITCH_TIMEOUT = 2.0

    def __init__(self, play_card_callbacks: Optional[PlayContentCallbacks] = None):
        self._backends: Dict[str, Any] = {}
        self._default_backend_name: Optional[str] = None
        self._active_backend_name: Optional[str] = None
        self._lock = threading.RLock()
        self._transition_seq = 0
        self._notified_active: Dict[str, bool] = {}
        self._reconciling_activation = False
        self._play_card_callbacks = play_card_callbacks

    def register_backend(self, name: str, backend: Any, make_active: bool = False) -> None:
        """Register a backend, selecting the first registered backend by default."""
        if not name:
            raise ValueError("Player backend name must not be empty")
        with self._lock:
            if name in self._backends:
                raise ValueError(f"Player backend '{name}' is already registered")
            self._backends[name] = backend
            if self._default_backend_name is None:
                self._default_backend_name = name
            should_select = self._active_backend_name is None or make_active
        if should_select:
            self._select_backend(name)

    @staticmethod
    def _set_backend_active(backend: Any, active: bool) -> None:
        set_active = getattr(backend, 'set_active', None)
        if callable(set_active):
            set_active(active)

    def _get_backend(self, name: str) -> Any:
        try:
            return self._backends[name]
        except KeyError:
            available = ', '.join(self._backends) or 'none'
            raise KeyError(
                f"Unknown player backend '{name}'. Available backends: {available}"
            ) from None

    def _get_active_backend(self) -> Any:
        if self._active_backend_name is None:
            raise RuntimeError("No player backend is registered")
        return self._get_backend(self._active_backend_name)

    def _get_default_backend_name(self) -> str:
        if self._default_backend_name is None:
            raise RuntimeError("No player backend is registered")
        return self._default_backend_name

    def _begin_transition(self) -> int:
        with self._lock:
            self._transition_seq += 1
            return self._transition_seq

    def _stop_backend_bounded(self, backend: Any) -> None:
        error = []

        def _runner():
            try:
                self._call_backend(backend, 'stop')
            except BaseException as exc:
                error.append(exc)

        worker = threading.Thread(target=_runner, daemon=True, name='PlayerStopSwitch')
        worker.start()
        worker.join(self.STOP_ON_SWITCH_TIMEOUT)
        if worker.is_alive():
            logger.warning(
                "Player backend '%s' stop() did not finish within %.2f s during switch; continuing",
                backend.__class__.__name__,
                self.STOP_ON_SWITCH_TIMEOUT,
            )
            return
        if error:
            raise error[0]

    def _select_backend(self, name: str, *, expected_seq: Optional[int] = None) -> Optional[Any]:
        with self._lock:
            backend = self._get_backend(name)
            if expected_seq is not None and self._transition_seq != expected_seq:
                return None
            if expected_seq is None:
                self._transition_seq += 1
                expected_seq = self._transition_seq
            previous_name = self._active_backend_name
            if previous_name == name:
                return backend
            previous_backend = (
                self._get_backend(previous_name) if previous_name is not None else None
            )

        if previous_backend is not None:
            self._stop_backend_bounded(previous_backend)

        with self._lock:
            if self._transition_seq != expected_seq:
                return None
            if self._active_backend_name == name:
                return backend
            self._active_backend_name = name

        self._sync_backend_activation()
        return backend

    def _next_activation_step_locked(self, target_name: Optional[str]):
        for name, backend in self._backends.items():
            if name != target_name and self._notified_active.get(name, False):
                return name, backend, False
        if (target_name is not None
                and target_name in self._backends
                and not self._notified_active.get(target_name, False)):
            return target_name, self._backends[target_name], True
        return None

    def _sync_backend_activation(self) -> None:
        """Reconcile backend set_active() states without holding self._lock across calls.

        Only one thread drives notifications at a time; concurrent callers return
        immediately and let the active driver converge to the latest target.
        """
        with self._lock:
            if self._reconciling_activation:
                return
            self._reconciling_activation = True
        try:
            while True:
                with self._lock:
                    step = self._next_activation_step_locked(self._active_backend_name)
                    if step is None:
                        self._reconciling_activation = False
                        return
                    name, backend, desired = step
                try:
                    self._set_backend_active(backend, desired)
                    if desired:
                        logger.info(f"Selected player backend '{name}'")
                except Exception:
                    logger.exception("Failed to set active=%s on player backend '%s'", desired, name)
                finally:
                    with self._lock:
                        self._notified_active[name] = desired
        except BaseException:
            with self._lock:
                self._reconciling_activation = False
            raise

    def _content_backend_name(self, provider=None, content_uri=None) -> str:
        if isinstance(content_uri, str) and content_uri.startswith('spotify:'):
            return provider or 'spotify'
        return provider or self._get_default_backend_name()

    def _resolve_content_backend_name(self, provider=None, content_uri=None) -> str:
        with self._lock:
            return self._content_backend_name(provider, content_uri)

    def _content_backend(self, provider=None, content_uri=None) -> Any:
        return self._select_backend(
            self._resolve_content_backend_name(provider, content_uri)
        )

    def _call_backend(self, backend: Any, method: str, *args, **kwargs):
        func = getattr(backend, method, None)
        if not callable(func):
            backend_name = backend.__class__.__name__
            raise NotImplementedError(
                f"Player backend '{backend_name}' does not support '{method}'"
            )
        return func(*args, **kwargs)

    def _call_named(self, backend_name: str, method: str, *args, **kwargs):
        with self._lock:
            backend = self._get_backend(backend_name)
        return self._call_backend(backend, method, *args, **kwargs)

    def _call_default(self, method: str, *args, **kwargs):
        with self._lock:
            backend = self._get_backend(self._get_default_backend_name())
        return self._call_backend(backend, method, *args, **kwargs)

    def _call_active(self, method: str, *args, **kwargs):
        with self._lock:
            backend = self._get_active_backend()
        return self._call_backend(backend, method, *args, **kwargs)

    @plugs.tag
    @plugs.concurrent
    def list_backends(self):
        with self._lock:
            return list(self._backends)

    @plugs.tag
    @plugs.concurrent
    def get_active_backend(self):
        with self._lock:
            return self._active_backend_name

    @plugs.tag
    @plugs.concurrent
    def get_default_backend(self):
        with self._lock:
            return self._default_backend_name

    @plugs.tag
    @plugs.concurrent
    def select_backend(self, name: str):
        """Stop the current backend and select another registered backend."""
        self._select_backend(name)
        return name

    @plugs.tag
    @plugs.concurrent
    def get_player_type_and_version(self):
        return self._call_active('get_player_type_and_version')

    @plugs.tag
    @plugs.concurrent
    def update(self):
        return self._call_default('update')

    @plugs.tag
    @plugs.concurrent
    def update_wait(self):
        return self._call_default('update_wait')

    @plugs.tag
    @plugs.concurrent
    def play(self, pos=None):
        """
        Start playback on the active backend

        :param pos: Optional position in the backend's current playlist, counting from 0.
                    Omit to start at the current position
        """
        # Forward only when given, so backends with an argument-less play() keep working
        if pos is None:
            return self._call_active('play')
        return self._call_active('play', pos)

    @plugs.tag
    @plugs.concurrent
    def stop(self):
        with self._lock:
            self._transition_seq += 1
            backend = self._get_active_backend()
        return self._call_backend(backend, 'stop')

    @plugs.tag
    @plugs.concurrent
    def pause(self, state: int = 1):
        return self._call_active('pause', state)

    @plugs.tag
    @plugs.concurrent
    def prev(self):
        return self._call_active('prev')

    @plugs.tag
    @plugs.concurrent
    def next(self):
        return self._call_active('next')

    @plugs.tag
    @plugs.concurrent
    def seek(self, new_time):
        return self._call_active('seek', new_time)

    @plugs.tag
    @plugs.concurrent
    def rewind(self):
        return self._call_active('rewind')

    @plugs.tag
    @plugs.concurrent
    def replay(self):
        return self._call_active('replay')

    @plugs.tag
    @plugs.concurrent
    def toggle(self):
        return self._call_active('toggle')

    @plugs.tag
    @plugs.concurrent
    def replay_if_stopped(self):
        return self._call_active('replay_if_stopped')

    @plugs.tag
    @plugs.concurrent
    def shuffle(self, option='toggle'):
        return self._call_active('shuffle', option)

    @plugs.tag
    @plugs.concurrent
    def repeat(self, option='toggle'):
        return self._call_active('repeat', option)

    @plugs.tag
    @plugs.concurrent
    def get_current_song(self, param):
        return self._call_active('get_current_song', param)

    @plugs.tag
    @plugs.concurrent
    def map_filename_to_playlist_pos(self, filename):
        return self._call_active('map_filename_to_playlist_pos', filename)

    @plugs.tag
    @plugs.concurrent
    def remove(self):
        return self._call_active('remove')

    @plugs.tag
    @plugs.concurrent
    def move(self):
        return self._call_active('move')

    def _start_content(self, backend_name: str, action):
        seq = self._begin_transition()
        backend = self._select_backend(backend_name, expected_seq=seq)
        if backend is None:
            return None
        return action(backend)

    @plugs.tag
    @plugs.concurrent
    def play_single(self, song_url, provider=None):
        backend_name = self._resolve_content_backend_name(provider, song_url)
        return self._start_content(
            backend_name,
            lambda backend: self._call_backend(backend, 'play_single', song_url),
        )

    @plugs.tag
    @plugs.concurrent
    def resume(self):
        return self._call_active('resume')

    @plugs.tag
    @plugs.concurrent
    def play_card(self, folder: str, recursive: bool = False):
        backend_name = self._resolve_content_backend_name()

        def _run(backend):
            is_second_swipe = self._call_backend(backend, 'is_second_swipe', folder)
            if is_second_swipe:
                if self._play_card_callbacks is not None:
                    self._play_card_callbacks.run_callbacks(folder, PlayCardState.secondSwipe)
                return self._call_backend(backend, 'play_second_swipe')

            if self._play_card_callbacks is not None:
                self._play_card_callbacks.run_callbacks(folder, PlayCardState.firstSwipe)
            return self._call_backend(backend, 'play_folder', folder, recursive)

        return self._start_content(backend_name, _run)

    @plugs.tag
    @plugs.concurrent
    def get_single_coverart(self, song_url, provider=None):
        return self._call_named(
            self._resolve_content_backend_name(provider, song_url),
            'get_single_coverart',
            song_url,
        )

    @plugs.tag
    @plugs.concurrent
    def get_album_coverart(
            self,
            albumartist: str,
            album: str,
            content_uri=None,
            provider=None):
        backend_name = self._resolve_content_backend_name(provider, content_uri)
        args = (albumartist, album, content_uri) if content_uri else (albumartist, album)
        return self._call_named(backend_name, 'get_album_coverart', *args)

    @plugs.tag
    @plugs.concurrent
    def flush_coverart_cache(self):
        return self._call_default('flush_coverart_cache')

    @plugs.tag
    @plugs.concurrent
    def get_folder_content(self, folder: str):
        return self._call_default('get_folder_content', folder)

    @plugs.tag
    @plugs.concurrent
    def play_folder(self, folder: str, recursive: bool = False) -> None:
        backend_name = self._resolve_content_backend_name()
        return self._start_content(
            backend_name,
            lambda backend: self._call_backend(backend, 'play_folder', folder, recursive),
        )

    @plugs.tag
    @plugs.concurrent
    def play_album(
            self,
            albumartist: str,
            album: str,
            content_uri=None,
            provider=None):
        backend_name = self._resolve_content_backend_name(provider, content_uri)
        args = (albumartist, album, content_uri) if content_uri else (albumartist, album)
        return self._start_content(
            backend_name,
            lambda backend: self._call_backend(backend, 'play_album', *args),
        )

    @plugs.tag
    @plugs.concurrent
    def queue_load(self, folder):
        return self._call_default('queue_load', folder)

    @plugs.tag
    @plugs.concurrent
    def playerstatus(self):
        return self._call_active('playerstatus')

    @plugs.tag
    @plugs.concurrent
    def playlistinfo(self):
        return self._call_active('playlistinfo')

    @plugs.tag
    @plugs.concurrent
    def list_all_dirs(self):
        return self._call_default('list_all_dirs')

    @plugs.tag
    @plugs.concurrent
    def list_albums(self, provider=None):
        with self._lock:
            if provider:
                backends = [(provider, self._get_backend(provider))]
            else:
                backends = list(self._backends.items())
        if provider or len(backends) == 1:
            return self._call_backend(backends[0][1], 'list_albums')

        result = []
        for name, backend in backends:
            try:
                result.extend(self._call_backend(backend, 'list_albums') or [])
            except Exception as error:
                logger.warning("Could not read '%s' player catalog: %s", name, error)
        return result

    @plugs.tag
    @plugs.concurrent
    def list_library_sources(self):
        with self._lock:
            backends = list(self._backends.values())
        result = []
        for backend in backends:
            source = getattr(backend, 'library_source', None)
            if callable(source):
                source_metadata = source()
                if source_metadata:
                    result.append(source_metadata)
        return result

    @plugs.tag
    @plugs.concurrent
    def list_library_items(self, provider=None, content_types=None):
        with self._lock:
            backend_names = [provider] if provider else list(self._backends)
            backends = [(name, self._get_backend(name)) for name in backend_names]
        result = []
        for name, backend in backends:
            try:
                result.extend(
                    self._call_backend(
                        backend,
                        'list_library_items',
                        content_types,
                    ) or []
                )
            except Exception as error:
                if provider:
                    raise
                logger.warning("Could not read '%s' player catalog: %s", name, error)
        return result

    @plugs.tag
    @plugs.concurrent
    def list_songs_by_artist_and_album(
            self,
            albumartist,
            album,
            content_uri=None,
            provider=None):
        backend_name = self._resolve_content_backend_name(provider, content_uri)
        args = (albumartist, album, content_uri) if content_uri else (albumartist, album)
        return self._call_named(
            backend_name,
            'list_songs_by_artist_and_album',
            *args,
        )

    @plugs.tag
    @plugs.concurrent
    def get_song_by_url(self, song_url, provider=None):
        return self._call_named(
            self._resolve_content_backend_name(provider, song_url),
            'get_song_by_url',
            song_url,
        )

    def get_volume(self):
        return self._call_active('get_volume')

    def set_volume(self, volume):
        return self._call_active('set_volume', volume)

    def exit(self):
        with self._lock:
            backends = list(reversed(self._backends.values()))
        return [
            self._call_backend(backend, 'exit')
            for backend in backends
        ]
