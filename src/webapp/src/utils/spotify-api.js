const SPOTIFY_ENDPOINT = '/api/v1/spotify';
const REQUEST_TIMEOUT_MS = 15000;

class SpotifyApiError extends Error {
  constructor(code, message, status = 0) {
    super(message);
    this.name = 'SpotifyApiError';
    this.code = code;
    this.status = status;
  }
}

const spotifyRequest = async (path = '', options = {}) => {
  const controller = new AbortController();
  const externalSignal = options.signal;
  let timedOut = false;
  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    }
    else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, REQUEST_TIMEOUT_MS);

  let response;
  let data = {};
  try {
    response = await fetch(`${SPOTIFY_ENDPOINT}${path}`, {
      ...options,
      signal: controller.signal,
    });
    if (response.status !== 204) {
      try {
        data = await response.json();
      }
      catch (parseError) {
        if (parseError?.name === 'AbortError') {
          throw parseError;
        }
        // The generic response below covers invalid error bodies.
      }
    }
  }
  catch (error) {
    if (error?.name === 'AbortError' && timedOut) {
      throw new SpotifyApiError('request_timeout', 'Request timed out.', 0);
    }
    throw error;
  }
  finally {
    clearTimeout(timeoutId);
    if (externalSignal) {
      externalSignal.removeEventListener('abort', onExternalAbort);
    }
  }
  if (!response.ok) {
    throw new SpotifyApiError(
      data?.error?.code || 'request_failed',
      data?.error?.message || `Request failed with status ${response.status}.`,
      response.status,
    );
  }
  return data;
};

const getSpotifyStatus = (options = {}) => spotifyRequest('', options);

const startSpotifyAuthorization = () => spotifyRequest('/oauth/start', {
  method: 'POST',
});

const completeSpotifyAuthorization = (redirectUrl) => spotifyRequest('/oauth/complete', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ redirect_url: redirectUrl }),
});

const disconnectSpotify = () => spotifyRequest('', {
  method: 'DELETE',
});

const getSpotifyLibrary = (options = {}) => spotifyRequest('/library', options);

const setSpotifyLibraryMode = (mode) => spotifyRequest('/library', {
  method: 'PUT',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ mode }),
});

const addSpotifyLibraryItem = (link) => spotifyRequest('/library/items', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ link }),
});

const removeSpotifyLibraryItem = (uri) => spotifyRequest('/library/items', {
  method: 'DELETE',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ uri }),
});

const removeSpotifyLibraryItems = (uris) => spotifyRequest('/library/items', {
  method: 'DELETE',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ uris }),
});

export {
  SpotifyApiError,
  addSpotifyLibraryItem,
  completeSpotifyAuthorization,
  disconnectSpotify,
  getSpotifyLibrary,
  getSpotifyStatus,
  removeSpotifyLibraryItem,
  removeSpotifyLibraryItems,
  setSpotifyLibraryMode,
  startSpotifyAuthorization,
};
