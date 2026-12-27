"""HTTP and WebSocket API for browser clients."""

__all__ = ['ApiServer']


def __getattr__(name):
    if name == 'ApiServer':
        from jukebox.api.server import ApiServer
        return ApiServer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
