"""Spotify playback backend controlled through the official Web API."""

import logging
import threading
import time

import jukebox.multitimer as multitimer
import jukebox.publishing as publishing

from ..spotify import SpotifyCatalog, SpotifyError, _first_image


logger = logging.getLogger('jb.player.spotify')
TRANSFER_RETRY_DELAY = 0.5
# Without playback, slow the status poll down to IDLE_POLL_INTERVAL_SECONDS
# (honoring 429 Retry-After cooldowns) so external Spotify Connect playback and
# recovery from outages are still detected without exhausting the Web API limit.
IDLE_AFTER_SECONDS = 120
IDLE_POLL_INTERVAL_SECONDS = 60
SLEEP_AFTER_SECONDS = 600


class SpotifyPlayer:
    """Control a configured Spotify Soloist receiver through the Web API."""

    def __init__(self, service, poll_interval=1.0, clock=time.monotonic, on_external_playback=None):
        self.service = service
        self.api = service.api
        self.catalog = service.catalog
        self.device_name = service.device_name
        self._on_external_playback = on_external_playback
        self._active = False
        self._device_id = None
        self._last_playback_body = None
        self._status = self._empty_status()
        self._lock = threading.RLock()
        self._clock = clock
        self._last_activity = clock()
        self._last_poll = None
        self._sleeping = False
        self._poll_seq = 0
        self._applied_seq = 0
        self._published_seq = 0
        self._state_epoch = 0
        self._reset_epoch = 0
        self._status_timer = multitimer.GenericEndlessTimerClass(
            'spotify.timer_status',
            poll_interval,
            self._poll_status_tick,
        )
        self._status_timer.start()

    def set_active(self, active):
        should_trigger = False
        with self._lock:
            was_active = self._active
            self._active = active
            if active:
                if not was_active:
                    self._state_epoch += 1
                self._last_activity = self._clock()
                self._sleeping = False
                should_trigger = not was_active and self._status.get('state') != 'play'
                self._publish_status_locked()
        if should_trigger:
            trigger = getattr(self._status_timer, 'trigger', None)
            if callable(trigger):
                trigger()

    def get_player_type_and_version(self):
        return 'Spotify Web API with Spotify Soloist'

    def _current_reset_epoch(self):
        with self._lock:
            return self._reset_epoch

    def _raise_if_reset_locked(self, reset_epoch):
        if self._reset_epoch != reset_epoch:
            raise SpotifyError(
                'Spotify state was reset while the request was in progress.',
                status=409,
                code='spotify_state_reset',
            )

    def _resolve_reset_epoch_locked(self, reset_epoch):
        if reset_epoch is None:
            return self._reset_epoch
        self._raise_if_reset_locked(reset_epoch)
        return reset_epoch

    def play(self, pos=None):
        if pos is not None:
            raise NotImplementedError('Spotify does not support playback by queue position.')
        reset_epoch = self._start_playback()
        self._poll_status(expected_reset_epoch=reset_epoch, raise_on_reset=True)

    def stop(self):
        with self._lock:
            device_id = self._device_id
            epoch = self._state_epoch
        if self.service.oauth.connected and device_id:
            try:
                self.api.put('/me/player/pause', params={'device_id': device_id})
            except SpotifyError as error:
                if error.status == 404:
                    with self._lock:
                        if self._device_id == device_id:
                            self._device_id = None
                elif error.status != 403:
                    logger.warning('Could not pause Spotify during stop: %s', error)
        with self._lock:
            if self._state_epoch != epoch:
                return
            self._poll_seq += 1
            self._applied_seq = self._poll_seq
            self._status = self._empty_status()
            self._publish_status_locked()

    def reset_state(self):
        """Clear cached device and playback state (for example on disconnect)."""
        with self._lock:
            self._state_epoch += 1
            self._reset_epoch += 1
            self._poll_seq += 1
            self._applied_seq = self._poll_seq
            self._device_id = None
            self._last_playback_body = None
            self._status = self._empty_status()
            self._publish_status_locked()

    def pause(self, state=1):
        if int(state):
            reset_epoch = self._current_reset_epoch()
            self.api.put(
                '/me/player/pause',
                params=self._require_device_params(reset_epoch=reset_epoch),
            )
            self._poll_status(expected_reset_epoch=reset_epoch)
        else:
            self.play()

    def prev(self):
        reset_epoch = self._current_reset_epoch()
        self.api.post(
            '/me/player/previous',
            params=self._require_device_params(reset_epoch=reset_epoch),
        )
        self._poll_status(expected_reset_epoch=reset_epoch)

    def next(self):
        reset_epoch = self._current_reset_epoch()
        self.api.post(
            '/me/player/next',
            params=self._require_device_params(reset_epoch=reset_epoch),
        )
        self._poll_status(expected_reset_epoch=reset_epoch)

    def seek(self, new_time):
        reset_epoch = self._current_reset_epoch()
        self.api.put(
            '/me/player/seek',
            params={
                **self._require_device_params(reset_epoch=reset_epoch),
                'position_ms': int(float(new_time) * 1000),
            },
        )
        self._poll_status(expected_reset_epoch=reset_epoch)

    def rewind(self):
        return self.seek(0)

    def replay(self):
        return self.seek(0)

    def has_last_playback(self):
        with self._lock:
            return self._last_playback_body is not None

    def toggle(self):
        with self._lock:
            state = self._status.get('state')
            last_body = self._last_playback_body
            reset_epoch = self._reset_epoch
        if state == 'play':
            return self.pause(1)
        if state == 'stop' and last_body is not None:
            reset_epoch = self._start_playback(last_body, reset_epoch=reset_epoch)
            self._poll_status(expected_reset_epoch=reset_epoch, raise_on_reset=True)
            return None
        return self.play()

    def replay_if_stopped(self):
        with self._lock:
            state = self._status.get('state')
            last_body = self._last_playback_body
            reset_epoch = self._reset_epoch
        if state == 'stop':
            reset_epoch = self._start_playback(last_body, reset_epoch=reset_epoch)
            self._poll_status(expected_reset_epoch=reset_epoch, raise_on_reset=True)

    def shuffle(self, option='toggle'):
        current = self._status.get('random') == '1'
        enabled = not current if option == 'toggle' else option == 'enable'
        reset_epoch = self._current_reset_epoch()
        self.api.put(
            '/me/player/shuffle',
            params={
                **self._require_device_params(reset_epoch=reset_epoch),
                'state': str(enabled).lower(),
            },
        )
        self._poll_status(expected_reset_epoch=reset_epoch)

    def repeat(self, option='toggle'):
        current = self._status.get('repeat') == '1'
        single = self._status.get('single') == '1'
        if option == 'toggle':
            if not current:
                state = 'context'
            elif not single:
                state = 'track'
            else:
                state = 'off'
        elif option in ('toggle_repeat', 'enable_repeat'):
            state = 'off' if current else 'context'
        elif option in ('toggle_repeat_single', 'enable_repeat_single'):
            state = 'off' if single else 'track'
        else:
            state = 'off'
        reset_epoch = self._current_reset_epoch()
        self.api.put(
            '/me/player/repeat',
            params={
                **self._require_device_params(reset_epoch=reset_epoch),
                'state': state,
            },
        )
        self._poll_status(expected_reset_epoch=reset_epoch)

    def get_current_song(self, param):
        return self._status.get(param) if param else self._status

    def play_single(self, song_url):
        reset_epoch = self._start_playback({'uris': [song_url]})
        self._poll_status(expected_reset_epoch=reset_epoch, raise_on_reset=True)

    def play_album(self, albumartist, album, content_uri=None):
        if not content_uri:
            raise SpotifyError(
                'Spotify album and playlist cards require a content_uri.',
                code='missing_spotify_uri',
            )
        reset_epoch = self._current_reset_epoch()
        if content_uri == SpotifyCatalog.SAVED_TRACKS_URI:
            track_uris = self.catalog.saved_track_uris()
            if not track_uris:
                raise SpotifyError('The Spotify Liked Songs collection is empty.')
            body = {'uris': track_uris}
        elif content_uri.startswith('spotify:track:'):
            body = {'uris': [content_uri]}
        else:
            body = {'context_uri': content_uri}
        reset_epoch = self._start_playback(body, reset_epoch=reset_epoch)
        self._poll_status(expected_reset_epoch=reset_epoch, raise_on_reset=True)

    def get_single_coverart(self, song_url):
        return self.catalog.get_song(song_url).get('cover_url')

    def get_album_coverart(self, albumartist, album, content_uri=None):
        return self.catalog.get_cover_url(content_uri)

    def playerstatus(self):
        with self._lock:
            return dict(self._status)

    def playlistinfo(self):
        with self._lock:
            status = dict(self._status)
        return [status] if status.get('songid') else []

    def list_albums(self):
        return self.catalog.list_albums()

    def library_source(self):
        return {
            'id': 'spotify',
            'label': 'Spotify',
            'views': [
                {
                    'id': 'albums',
                    'label': 'Albums',
                    'kind': 'items',
                    'content_types': ['album'],
                },
                {
                    'id': 'playlists',
                    'label': 'Playlists',
                    'kind': 'items',
                    'content_types': ['playlist'],
                },
                {
                    'id': 'tracks',
                    'label': 'Tracks',
                    'kind': 'items',
                    'content_types': ['track', 'collection'],
                },
            ],
        }

    def list_library_items(self, content_types=None):
        return self.catalog.list_library_items(content_types)

    def list_songs_by_artist_and_album(self, albumartist, album, content_uri=None):
        if not content_uri:
            raise SpotifyError(
                'Spotify catalog requests require a content_uri.',
                code='missing_spotify_uri',
            )
        return self.catalog.list_songs(
            content_uri,
            albumartist=albumartist,
            album=album,
        )

    def get_song_by_url(self, song_url):
        return [self.catalog.get_song(song_url)]

    def exit(self, timeout=0.2):
        self._status_timer.close(timeout=timeout)
        worker = self._status_timer.timer_thread
        if worker is not None and callable(getattr(worker, 'is_alive', None)) and worker.is_alive():
            logger.warning(
                "Spotify status timer did not finish within %.2f s during exit; continuing",
                timeout,
            )
            return None
        return worker

    def _start_playback(self, body=None, *, reset_epoch=None):
        with self._lock:
            reset_epoch = self._resolve_reset_epoch_locked(reset_epoch)
            self._state_epoch += 1
        device_id, transferred = self._ensure_device(reset_epoch=reset_epoch)
        with self._lock:
            self._raise_if_reset_locked(reset_epoch)
        try:
            self.api.put(
                '/me/player/play',
                params={'device_id': device_id},
                json_body=body,
            )
        except SpotifyError as error:
            with self._lock:
                self._raise_if_reset_locked(reset_epoch)
            is_transfer_race = (
                transferred
                and error.status == 403
                and 'restriction violated' in str(error).lower()
            )
            if not is_transfer_race:
                raise
            logger.info(
                "Retrying playback after activating Spotify device '%s'",
                self.device_name,
            )
            time.sleep(TRANSFER_RETRY_DELAY)
            with self._lock:
                self._raise_if_reset_locked(reset_epoch)
            self.api.put(
                '/me/player/play',
                params={'device_id': device_id},
                json_body=body,
            )
        with self._lock:
            self._raise_if_reset_locked(reset_epoch)
            if body is not None:
                self._last_playback_body = body
        return reset_epoch

    def prepare_playback(self):
        """Verify connection and target device before stopping another backend."""
        with self._lock:
            if not self.service.oauth.connected:
                raise SpotifyError(
                    'Connect a Spotify account before using this feature.',
                    status=401,
                    code='spotify_not_connected',
                )
            reset_epoch = self._reset_epoch
        self._ensure_device(transfer=False, reset_epoch=reset_epoch)

    def _ensure_device(self, *, transfer=True, reset_epoch=None):
        with self._lock:
            reset_epoch = self._resolve_reset_epoch_locked(reset_epoch)
        payload = self.api.get('/me/player/devices') or {}
        with self._lock:
            self._raise_if_reset_locked(reset_epoch)
        devices = payload.get('devices') or []
        matching = next(
            (device for device in devices if device.get('name') == self.device_name),
            None,
        )
        if matching is None:
            check_expired = getattr(self.service, 'receiver_expired', None)
            if callable(check_expired) and check_expired(refresh=True):
                raise SpotifyError(
                    'Spotify Soloist has expired (exit status 10). Update it with '
                    "'installation/components/install_soloist.sh && systemctl --user restart soloist'.",
                    status=503,
                    code='soloist_expired',
                )
            raise SpotifyError(
                f"Spotify Connect device '{self.device_name}' is not available. "
                'Start Spotify Soloist and connect to it once from a Spotify app.',
                code='spotify_device_unavailable',
            )
        device_id = matching['id']
        with self._lock:
            self._raise_if_reset_locked(reset_epoch)
            self._device_id = device_id
        transferred = transfer and not matching.get('is_active')
        if transferred:
            self.api.put(
                '/me/player',
                json_body={'device_ids': [device_id], 'play': False},
            )
            with self._lock:
                self._raise_if_reset_locked(reset_epoch)
        return device_id, transferred

    def _device_params(self):
        with self._lock:
            return {'device_id': self._device_id} if self._device_id else {}

    def _require_device_params(self, *, reset_epoch=None):
        with self._lock:
            reset_epoch = self._resolve_reset_epoch_locked(reset_epoch)
            if self._device_id:
                return {'device_id': self._device_id}
        device_id, _ = self._ensure_device(transfer=False, reset_epoch=reset_epoch)
        return {'device_id': device_id}

    def _enter_sleep_locked(self, now, idle_for):
        self._sleeping = True
        self._last_poll = now
        logger.info(
            'Spotify idle for %d s; keeping slow status polling every %d s',
            int(idle_for),
            IDLE_POLL_INTERVAL_SECONDS,
        )
        if self._status.get('state') != 'play':
            return None
        self._poll_seq += 1
        self._applied_seq = self._poll_seq
        self._status = self._empty_status()
        return dict(self._status)

    def _should_wait_slow_poll_locked(self, now):
        return (
            self._last_poll is not None
            and now - self._last_poll < IDLE_POLL_INTERVAL_SECONDS
        )

    def _poll_status_tick(self):
        """Timer callback: poll quickly while playing, then slow down when idle."""
        allow_inactive = False
        should_poll = True
        with self._lock:
            if not self.service.oauth.connected:
                return
            now = self._clock()
            if not self._active:
                allow_inactive = True
                should_poll = not self._should_wait_slow_poll_locked(now)
            else:
                idle_for = now - self._last_activity
                if idle_for >= SLEEP_AFTER_SECONDS and not self._sleeping:
                    if self._enter_sleep_locked(now, idle_for) is not None:
                        self._publish_status_locked()
                    should_poll = False
                elif idle_for >= IDLE_AFTER_SECONDS:
                    should_poll = not self._should_wait_slow_poll_locked(now)
        if should_poll:
            self._refresh_status(allow_inactive=allow_inactive)

    def _poll_status(self, *, expected_reset_epoch=None, raise_on_reset=False):
        """Refresh status after a command; commands count as activity and wake the poller."""
        with self._lock:
            if expected_reset_epoch is not None:
                if raise_on_reset:
                    self._raise_if_reset_locked(expected_reset_epoch)
                elif self._reset_epoch != expected_reset_epoch:
                    return
            self._last_activity = self._clock()
            self._sleeping = False
        self._refresh_status(expected_reset_epoch=expected_reset_epoch)
        if expected_reset_epoch is not None and raise_on_reset:
            with self._lock:
                self._raise_if_reset_locked(expected_reset_epoch)

    def _apply_polled_playback(self, seq, playback):
        device = playback.get('device') if isinstance(playback, dict) else None
        device = device if isinstance(device, dict) else {}
        is_this_device = device.get('name') == self.device_name
        next_status = self._normalize_status(playback) if is_this_device else self._empty_status()
        notify_external = False
        with self._lock:
            if seq < self._applied_seq:
                return False
            self._applied_seq = seq
            if is_this_device:
                self._device_id = device.get('id')
            self._status = next_status
            if next_status.get('state') == 'play':
                self._last_activity = self._clock()
                self._sleeping = False
                if not self._active:
                    notify_external = True
            if self._active:
                self._publish_status_locked()
        return notify_external

    def _refresh_status(self, *, allow_inactive=False, expected_reset_epoch=None):
        with self._lock:
            if expected_reset_epoch is not None and self._reset_epoch != expected_reset_epoch:
                return
            if (not self._active and not allow_inactive) or not self.service.oauth.connected:
                return
            self._last_poll = self._clock()
            reset_epoch = self._reset_epoch
            self._poll_seq += 1
            seq = self._poll_seq
        try:
            playback = self.api.get('/me/player')
            notify_external = self._apply_polled_playback(seq, playback)
            if notify_external and self._on_external_playback is not None:
                with self._lock:
                    still_current = (
                        self._reset_epoch == reset_epoch
                        and self._applied_seq == seq
                    )
                if still_current:
                    self._on_external_playback()
                    with self._lock:
                        if self._active and self._published_seq < seq:
                            self._publish_status_locked()
        except SpotifyError as error:
            logger.warning('Could not update Spotify playback status: %s', error)
        except Exception:
            logger.exception('Unexpected error updating Spotify playback status')

    def _publish_status_locked(self):
        if self._active:
            self._published_seq = max(self._published_seq, self._applied_seq)
            publishing.get_publisher().send('playerstatus', dict(self._status))

    def _publish_status(self):
        with self._lock:
            self._publish_status_locked()

    @staticmethod
    def _empty_status():
        return {
            'state': 'stop',
            'elapsed': '0.0',
            'duration': '0.0',
            'random': '0',
            'repeat': '0',
            'single': '0',
            'provider': 'spotify',
        }

    @classmethod
    def _normalize_status(cls, playback):
        if not isinstance(playback, dict) or not isinstance(playback.get('item'), dict):
            return cls._empty_status()
        track = playback['item']
        album = track.get('album') if isinstance(track.get('album'), dict) else {}
        artists = track.get('artists') or []
        repeat_state = playback.get('repeat_state')
        return {
            'state': 'play' if playback.get('is_playing') else 'pause',
            'songid': track.get('uri') or track.get('id'),
            'song': str(track.get('track_number') or ''),
            'title': track.get('name') or '',
            'artist': ', '.join(
                artist.get('name', '')
                for artist in artists
                if isinstance(artist, dict) and artist.get('name')
            ),
            'album': album.get('name') or '',
            'file': track.get('uri'),
            'elapsed': str(float(playback.get('progress_ms') or 0) / 1000),
            'duration': str(float(track.get('duration_ms') or 0) / 1000),
            'random': '1' if playback.get('shuffle_state') else '0',
            'repeat': '1' if repeat_state in ('context', 'track') else '0',
            'single': '1' if repeat_state == 'track' else '0',
            'provider': 'spotify',
            'cover_url': _first_image(album.get('images')),
        }
