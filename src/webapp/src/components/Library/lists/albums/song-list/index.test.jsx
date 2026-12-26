import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import request from '../../../../../utils/request';
import SongList from './index';

vi.mock('../../../../../utils/request', () => ({
  default: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key, options) => options?.defaultValue || key,
  }),
}));

afterEach(() => {
  vi.clearAllMocks();
});

test('handles percent signs in album/artist route params and displays playback errors', async () => {
  const user = userEvent.setup();
  const artist = '50% Band';
  const album = '100% Hits %20Vol';
  request
    .mockResolvedValueOnce({
      result: [{ file: 'spotify:track:1', title: 'Track 1', artist, duration: 120, provider: 'spotify' }],
    })
    .mockResolvedValueOnce({ error: 'Spotify Soloist has expired.' });

  render(
    <MemoryRouter
      initialEntries={[
        `/library/spotify/albums/${encodeURIComponent(artist)}/${encodeURIComponent(album)}?content_uri=spotify:album:1`,
      ]}
    >
      <Routes>
        <Route
          path="/library/:provider/:view/:artist/:album"
          element={<SongList isSelecting={false} registerMusicToCard={vi.fn()} />}
        />
      </Routes>
    </MemoryRouter>,
  );

  await waitFor(() => expect(request).toHaveBeenCalledWith('songList', {
    album,
    albumartist: artist,
    content_uri: 'spotify:album:1',
    provider: 'spotify',
  }));
  expect(await screen.findByText('Track 1')).toBeVisible();

  await user.click(screen.getByRole('button', { name: 'Play' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Spotify Soloist has expired.');
});
