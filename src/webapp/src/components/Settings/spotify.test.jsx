import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  afterEach,
  beforeEach,
  expect,
  test,
  vi,
} from 'vitest';

import {
  completeSpotifyAuthorization,
  getSpotifyLibrary,
  getSpotifyStatus,
  startSpotifyAuthorization,
} from '../../utils/spotify-api';
import SettingsSpotify, { needsPastedRedirect } from './spotify';

vi.mock('../../utils/spotify-api', () => ({
  completeSpotifyAuthorization: vi.fn(),
  disconnectSpotify: vi.fn(),
  getSpotifyLibrary: vi.fn(),
  getSpotifyStatus: vi.fn(),
  setSpotifyLibraryMode: vi.fn(),
  startSpotifyAuthorization: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key, options) => (options?.device ? `${key}:${options.device}` : key),
  }),
}));

const LOOPBACK_REDIRECT = 'http://127.0.0.1:3000/api/v1/spotify/oauth/callback';
const PASTED = `${LOOPBACK_REDIRECT}?code=abc&state=xyz`;

const spotifyStatus = (overrides = {}) => ({
  enabled: true,
  configured: true,
  connected: false,
  redirect_uri: LOOPBACK_REDIRECT,
  device_name: 'Living Room',
  ...overrides,
});

let popup;

beforeEach(() => {
  popup = { closed: false, close: vi.fn(), location: {} };
  vi.spyOn(window, 'open').mockReturnValue(popup);
  getSpotifyLibrary.mockResolvedValue(null);
  startSpotifyAuthorization.mockResolvedValue({
    authorization_url: 'https://accounts.spotify.com/authorize?state=xyz',
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

test.each([
  [LOOPBACK_REDIRECT, 'http://phoniebox.local', true],
  ['http://[::1]:3000/api/v1/spotify/oauth/callback', 'http://phoniebox.local', true],
  [LOOPBACK_REDIRECT, 'http://127.0.0.1:3000', false],
  ['https://phoniebox.example/api/v1/spotify/oauth/callback', 'http://phoniebox.local', false],
  ['not a url', 'http://phoniebox.local', false],
  [undefined, 'http://phoniebox.local', false],
])('needsPastedRedirect(%s) from %s is %s', (redirectUri, origin, expected) => {
  expect(needsPastedRedirect(redirectUri, origin)).toBe(expected);
});

test('completes a loopback authorization with the pasted address', async () => {
  const user = userEvent.setup();
  // Spotify only reports a connection once the pasted address completed the
  // authorization; polling before that must keep the dialog open.
  getSpotifyStatus.mockResolvedValue(spotifyStatus());
  completeSpotifyAuthorization.mockImplementation(async () => {
    getSpotifyStatus.mockResolvedValue(spotifyStatus({ connected: true }));
    return spotifyStatus({ connected: true });
  });

  render(<SettingsSpotify />);
  await user.click(await screen.findByRole('button', { name: 'settings.spotify.connect' }));

  expect(popup.location.href).toBe('https://accounts.spotify.com/authorize?state=xyz');
  expect(await screen.findByRole('dialog')).toHaveTextContent('settings.spotify.paste.title');
  const submit = screen.getByRole('button', { name: 'settings.spotify.paste.submit' });
  expect(submit).toBeDisabled();

  await user.click(screen.getByLabelText('settings.spotify.paste.field'));
  await user.paste(`  ${PASTED}  `);
  await user.click(submit);

  expect(completeSpotifyAuthorization).toHaveBeenCalledWith(PASTED);
  expect(popup.close).toHaveBeenCalled();
  expect(await screen.findByText('settings.spotify.states.connected')).toBeInTheDocument();

  // The receiver only plays after it was selected once in a Spotify app.
  const pairing = await screen.findByRole('dialog', { name: 'settings.spotify.pair.title' });
  expect(pairing).toHaveTextContent('settings.spotify.pair.step-device:Living Room');
  await waitFor(() => expect(
    screen.queryByRole('dialog', { name: 'settings.spotify.paste.title' }),
  ).not.toBeInTheDocument());

  await user.click(screen.getByRole('button', { name: 'settings.spotify.pair.done' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
});

test('keeps the dialog open and explains a rejected address', async () => {
  const user = userEvent.setup();
  getSpotifyStatus.mockResolvedValue(spotifyStatus());
  completeSpotifyAuthorization.mockRejectedValue(Object.assign(
    new Error('Paste the address of the page Spotify redirected to.'),
    { code: 'redirect_url_mismatch' },
  ));

  render(<SettingsSpotify />);
  await user.click(await screen.findByRole('button', { name: 'settings.spotify.connect' }));
  await user.click(await screen.findByLabelText('settings.spotify.paste.field'));
  await user.paste('https://accounts.spotify.com/authorize');
  await user.click(screen.getByRole('button', { name: 'settings.spotify.paste.submit' }));

  expect(await screen.findByText('settings.spotify.paste.errors.redirect_url_mismatch'))
    .toBeInTheDocument();
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  expect(popup.close).not.toHaveBeenCalled();
});

test('cancelling closes the Spotify window', async () => {
  const user = userEvent.setup();
  getSpotifyStatus.mockResolvedValue(spotifyStatus());

  render(<SettingsSpotify />);
  await user.click(await screen.findByRole('button', { name: 'settings.spotify.connect' }));
  await user.click(await screen.findByRole('button', { name: 'general.buttons.cancel' }));

  expect(popup.close).toHaveBeenCalled();
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(completeSpotifyAuthorization).not.toHaveBeenCalled();
});

test('does not ask for an address when the redirect reaches the Phoniebox', async () => {
  const user = userEvent.setup();
  getSpotifyStatus.mockResolvedValue(spotifyStatus({
    redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback',
  }));

  render(<SettingsSpotify />);
  await user.click(await screen.findByRole('button', { name: 'settings.spotify.connect' }));

  expect(startSpotifyAuthorization).toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

test('reminds to pair the receiver when the redirect reached the Phoniebox', async () => {
  const user = userEvent.setup();
  const direct = { redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback' };
  getSpotifyStatus.mockResolvedValue(spotifyStatus(direct));
  startSpotifyAuthorization.mockImplementation(async () => {
    getSpotifyStatus.mockResolvedValue(spotifyStatus({ ...direct, connected: true }));
    return { authorization_url: 'https://accounts.spotify.com/authorize?state=xyz' };
  });

  render(<SettingsSpotify />);
  await user.click(await screen.findByRole('button', { name: 'settings.spotify.connect' }));

  const pairing = await screen.findByRole(
    'dialog', { name: 'settings.spotify.pair.title' }, { timeout: 4000 },
  );
  expect(pairing).toHaveTextContent('settings.spotify.pair.step-device:Living Room');
  expect(popup.close).toHaveBeenCalled();
});

test('allows reopening the paste dialog for loopback redirect URIs after remount', async () => {
  const user = userEvent.setup();
  getSpotifyStatus.mockResolvedValue(spotifyStatus());
  completeSpotifyAuthorization.mockResolvedValue(spotifyStatus({ connected: true }));

  render(<SettingsSpotify />);
  const reopen = await screen.findByRole('button', { name: 'settings.spotify.paste.reopen' });
  await user.click(reopen);

  expect(await screen.findByRole('dialog', { name: 'settings.spotify.paste.title' })).toBeVisible();
  expect(startSpotifyAuthorization).not.toHaveBeenCalled();
});

test('guards status polling against overlapping requests and stops after timeout', async () => {
  vi.useFakeTimers();
  let resolveSlowPoll;
  getSpotifyStatus
    .mockResolvedValueOnce(spotifyStatus({ redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback' }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveSlowPoll = resolve; }))
    .mockResolvedValue(spotifyStatus({ redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback' }));

  render(<SettingsSpotify />);
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });

  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'settings.spotify.connect' }));
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(getSpotifyStatus).toHaveBeenCalledTimes(1);

  // First tick starts the slow poll; multiple subsequent ticks must not overlap.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1500);
    await vi.advanceTimersByTimeAsync(4500);
  });
  expect(getSpotifyStatus).toHaveBeenCalledTimes(2);

  // Finish the slow poll, then advance past the 10-minute expiration window.
  await act(async () => {
    resolveSlowPoll(spotifyStatus({ redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback' }));
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000 + 3000);
  });
  const countAfterTimeout = getSpotifyStatus.mock.calls.length;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(15000);
  });
  expect(getSpotifyStatus).toHaveBeenCalledTimes(countAfterTimeout);
  expect(screen.getByRole('alert')).toHaveTextContent('settings.spotify.poll-timeout');
});

test('keeps valid Spotify status and Disconnect action when library fetch fails', async () => {
  getSpotifyStatus.mockResolvedValueOnce(spotifyStatus({ connected: true }));
  getSpotifyLibrary.mockRejectedValueOnce(new Error('Could not read Spotify state'));

  render(<SettingsSpotify />);

  expect(await screen.findByText(/Could not read Spotify state/)).toBeInTheDocument();
  expect(screen.getByText('settings.spotify.states.connected')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'settings.spotify.disconnect' })).toBeInTheDocument();
  expect(screen.queryByRole('group', { name: 'settings.spotify.library.mode' })).not.toBeInTheDocument();
});

test('times out polling, re-enables Connect, and ignores a late resolution when a poll hangs', async () => {
  vi.useFakeTimers();
  let resolveHung;
  const direct = spotifyStatus({
    redirect_uri: 'https://phoniebox.example/api/v1/spotify/oauth/callback',
  });
  getSpotifyStatus
    .mockResolvedValueOnce(direct)
    .mockImplementationOnce(() => new Promise((resolve) => { resolveHung = resolve; }));

  render(<SettingsSpotify />);
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });

  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'settings.spotify.connect' }));
    await Promise.resolve();
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
  expect(getSpotifyStatus).toHaveBeenCalledTimes(2);
  const pollSignal = getSpotifyStatus.mock.calls[1][0]?.signal;

  await act(async () => {
    vi.setSystemTime(Date.now() + 10 * 60 * 1000 + 2000);
    await vi.advanceTimersByTimeAsync(2000);
  });

  expect(screen.getByRole('alert')).toHaveTextContent('settings.spotify.poll-timeout');
  expect(screen.getByRole('button', { name: 'settings.spotify.connect' })).toBeEnabled();
  expect(pollSignal?.aborted).toBe(true);

  // Interval must not fire further polls, and a late resolution from the hung request is ignored.
  await act(async () => {
    resolveHung(spotifyStatus({ ...direct, connected: true }));
    await Promise.resolve();
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(10000);
  });
  expect(getSpotifyStatus).toHaveBeenCalledTimes(2);
  expect(screen.getByRole('alert')).toHaveTextContent('settings.spotify.poll-timeout');
  expect(screen.queryByRole('dialog', { name: 'settings.spotify.pair.title' })).not.toBeInTheDocument();
});
