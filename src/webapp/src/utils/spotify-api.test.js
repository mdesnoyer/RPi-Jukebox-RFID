import {
  afterEach,
  beforeEach,
  expect,
  test,
  vi,
} from 'vitest';

import {
  addSpotifyLibraryItem,
  completeSpotifyAuthorization,
  disconnectSpotify,
  getSpotifyLibrary,
  getSpotifyStatus,
  removeSpotifyLibraryItem,
  removeSpotifyLibraryItems,
  setSpotifyLibraryMode,
  startSpotifyAuthorization,
} from './spotify-api';


const response = (body, options = {}) => ({
  json: vi.fn().mockResolvedValue(body),
  ok: options.ok ?? true,
  status: options.status ?? 200,
});

beforeEach(() => {
  global.fetch = vi.fn();
});

afterEach(() => {
  delete global.fetch;
});

test('loads status, starts PKCE authorization, and disconnects', async () => {
  fetch
    .mockResolvedValueOnce(response({ connected: false }))
    .mockResolvedValueOnce(response({ authorization_url: 'https://accounts.test' }))
    .mockResolvedValueOnce(response(null, { status: 204 }));

  await expect(getSpotifyStatus()).resolves.toEqual({ connected: false });
  await expect(startSpotifyAuthorization()).resolves.toEqual({
    authorization_url: 'https://accounts.test',
  });
  await expect(disconnectSpotify()).resolves.toEqual({});

  expect(fetch.mock.calls).toEqual([
    ['/api/v1/spotify', expect.objectContaining({ signal: expect.any(AbortSignal) })],
    ['/api/v1/spotify/oauth/start', expect.objectContaining({ method: 'POST', signal: expect.any(AbortSignal) })],
    ['/api/v1/spotify', expect.objectContaining({ method: 'DELETE', signal: expect.any(AbortSignal) })],
  ]);
});

test('completes authorization with a pasted redirect address', async () => {
  const redirectUrl = 'http://127.0.0.1:3000/api/v1/spotify/oauth/callback?code=c&state=s';
  fetch.mockResolvedValueOnce(response({ connected: true }));

  await expect(completeSpotifyAuthorization(redirectUrl)).resolves.toEqual({
    connected: true,
  });

  expect(fetch.mock.calls).toEqual([
    ['/api/v1/spotify/oauth/complete', expect.objectContaining({
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ redirect_url: redirectUrl }),
      signal: expect.any(AbortSignal),
    })],
  ]);
});

test('loads and updates the curated Spotify library', async () => {
  fetch
    .mockResolvedValueOnce(response({ mode: 'account', items: [] }))
    .mockResolvedValueOnce(response({ mode: 'curated', items: [] }))
    .mockResolvedValueOnce(response({ item: { content_uri: 'spotify:album:1' } }))
    .mockResolvedValueOnce(response({ mode: 'curated', items: [] }))
    .mockResolvedValueOnce(response({ mode: 'curated', items: [] }));

  await getSpotifyLibrary();
  await setSpotifyLibraryMode('curated');
  await addSpotifyLibraryItem('https://open.spotify.com/album/1');
  await removeSpotifyLibraryItem('spotify:album:1');
  await removeSpotifyLibraryItems([
    'spotify:album:1',
    'spotify:playlist:2',
  ]);

  expect(fetch.mock.calls).toEqual([
    ['/api/v1/spotify/library', expect.objectContaining({ signal: expect.any(AbortSignal) })],
    ['/api/v1/spotify/library', expect.objectContaining({
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: 'curated' }),
      signal: expect.any(AbortSignal),
    })],
    ['/api/v1/spotify/library/items', expect.objectContaining({
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        link: 'https://open.spotify.com/album/1',
      }),
      signal: expect.any(AbortSignal),
    })],
    ['/api/v1/spotify/library/items', expect.objectContaining({
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ uri: 'spotify:album:1' }),
      signal: expect.any(AbortSignal),
    })],
    ['/api/v1/spotify/library/items', expect.objectContaining({
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        uris: ['spotify:album:1', 'spotify:playlist:2'],
      }),
      signal: expect.any(AbortSignal),
    })],
  ]);
});

test('returns structured Spotify API errors', async () => {
  fetch.mockResolvedValue(response(
    { error: { code: 'spotify_not_configured', message: 'Configure it.' } },
    { ok: false, status: 400 },
  ));

  await expect(startSpotifyAuthorization()).rejects.toMatchObject({
    code: 'spotify_not_configured',
    message: 'Configure it.',
    status: 400,
  });
});

test('aborts timed-out requests and forwards caller abort signals', async () => {
  vi.useFakeTimers();
  try {
    fetch.mockImplementation((_url, { signal }) => (
      new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => {
          const error = new Error('aborted');
          error.name = 'AbortError';
          reject(error);
        });
      })
    ));

    const timedOut = getSpotifyStatus();
    const expectation = expect(timedOut).rejects.toMatchObject({
      code: 'request_timeout',
    });
    await vi.advanceTimersByTimeAsync(15000);
    await expectation;

    const external = new AbortController();
    const cancelled = getSpotifyStatus({ signal: external.signal });
    external.abort();
    await expect(cancelled).rejects.toMatchObject({ name: 'AbortError' });
  }
  finally {
    vi.useRealTimers();
  }
});
