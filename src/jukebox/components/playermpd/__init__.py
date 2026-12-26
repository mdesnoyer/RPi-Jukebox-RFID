"""Compatibility plugin for configurations which still load ``playermpd``."""

import logging

import jukebox.plugs as plugs

from components.player import play_card_callbacks
from components.player.backends.mpd import MpdLock, PlayerMPD
from components.player.coordinator import PlayerCoordinator
from components.player.mpd_plugin import initialize_mpd_player
from components.player.spotify_plugin import configure_spotify


logger = logging.getLogger('jb.player')
player_ctrl = None


@plugs.initialize
def initialize():
    global player_ctrl
    try:
        player_ctrl = initialize_mpd_player(__name__)
    except Exception:
        logger.exception("Failed to initialize MPD player; continuing with remaining backends")
        player_ctrl = PlayerCoordinator(play_card_callbacks)
        plugs.register(
            player_ctrl,
            name='ctrl',
            package=plugs.loaded_as(__name__),
            replace=True,
        )
    configure_spotify(player_ctrl)


@plugs.atexit
def atexit(**ignored_kwargs):
    return player_ctrl.exit() if player_ctrl is not None else []


__all__ = ['MpdLock', 'PlayerMPD', 'play_card_callbacks']
