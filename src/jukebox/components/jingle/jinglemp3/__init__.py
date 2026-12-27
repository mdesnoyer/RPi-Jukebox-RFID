"""
Generic MP3 jingle Service for jingle.JingleFactory
"""
import logging
import subprocess
from pathlib import Path
import jukebox.plugs as plugin
import jukebox.cfghandler

logger = logging.getLogger('jb.jingle.mp3')
cfg = jukebox.cfghandler.get_handler('jukebox')

JINGLE_TIMEOUT_SECONDS = 30
_INVALID_JINGLE_PATH_MSG = 'Jingle file must be an existing file inside an allowed audio directory.'
_MODULE_PATH = Path(__file__).resolve()
_JUKEBOX_DIR = _MODULE_PATH.parents[3]
_AUDIO_ROOT = _MODULE_PATH.parents[5] / 'resources' / 'audio'


def _get_allowed_jingle_roots():
    candidates = [_AUDIO_ROOT]
    try:
        import components.player
        music_library = components.player.get_music_library_path()
        if music_library:
            candidates.append(Path(music_library).expanduser())
    except Exception:
        pass

    roots = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir():
            roots.append(resolved)
    return roots


def _resolve_jingle_path(filename):
    if not isinstance(filename, str) or not filename or '\x00' in filename or '://' in filename:
        raise ValueError(_INVALID_JINGLE_PATH_MSG)

    allowed_roots = _get_allowed_jingle_roots()
    raw_path = Path(filename)
    if raw_path.is_absolute():
        candidates = (raw_path,)
    else:
        candidates = (Path.cwd() / raw_path, _JUKEBOX_DIR / raw_path)

    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=False)
            if any(resolved.is_relative_to(root) for root in allowed_roots) and resolved.is_file():
                return resolved
        except OSError:
            continue

    raise ValueError(_INVALID_JINGLE_PATH_MSG)


# ---------------------------------------------------------------------------
# MP3 Jingle Service
# ---------------------------------------------------------------------------
# A generic mp3 player service for the jingle playback

@plugin.register(auto_tag=True)
class JingleMp3Play:
    """Jingle Service for playing MP3 files"""

    def play(self, filename):
        """Play the MP3 file"""
        resolved_path = _resolve_jingle_path(filename)
        subargs = cfg.getn('jinglemp3', 'call_parameters', default=[])
        try:
            res = subprocess.run(
                ['mpg123', '-q', *subargs, '--', str(resolved_path)],
                capture_output=True,
                timeout=JINGLE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"Playing MP3 timed out after {JINGLE_TIMEOUT_SECONDS}s: {resolved_path}")
            return
        if res.stderr != b'':
            logger.error(f"Playing MP3: {res.stderr}")


class JingleMp3PlayBuilder:

    def __init__(self):
        """
        Builder instantiates JingleMp3Play during init and not during first call because
        we want JingleMp3Play registers as plugin function in any case if this plugin is loaded
        (and not only on first use!)
        """
        self._instance = JingleMp3Play(plugin_name='jinglemp3', plugin_register=True)

    def __call__(self, *args, **kwargs):
        return self._instance


# ---------------------------------------------------------------------------
# Plugin Initializer / Finalizer
# ---------------------------------------------------------------------------

@plugin.initialize
def initialize():
    jingle = plugin.get('jingle')
    jingle.factory.register("mp3", JingleMp3PlayBuilder())
