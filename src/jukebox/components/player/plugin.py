"""Player plugin entry point with MPD as the default backend."""

import logging

import components.player
import jukebox.plugs as plugs

from .coordinator import PlayerCoordinator
from .mpd_plugin import initialize_mpd_player
from .spotify_plugin import configure_spotify


logger = logging.getLogger('jb.player')
player_ctrl = None


@plugs.initialize
def initialize():
    global player_ctrl
    try:
        player_ctrl = initialize_mpd_player(__name__)
    except Exception:
        logger.exception("Failed to initialize MPD player; continuing with remaining backends")
        player_ctrl = PlayerCoordinator(components.player.play_card_callbacks)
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
