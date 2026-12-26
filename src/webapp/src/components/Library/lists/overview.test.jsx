import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import AppSettingsContext from '../../../context/appsettings/context';
import request from '../../../utils/request';
import LibraryOverview from './overview';

vi.mock('../../../utils/request', () => ({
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

test('shows local albums immediately even when Spotify fails or stalls', async () => {
  request.mockImplementation((command, kwargs) => {
    expect(command).toBe('libraryItems');
    if (kwargs.provider === 'mpd') {
      return Promise.resolve({
        result: [{
          album: 'Local Stories',
          albumartist: 'Reader',
          provider: 'mpd',
          content_type: 'album',
        }],
      });
    }
    return Promise.resolve({ error: 'Request timed out' });
  });

  const sources = [
    { id: 'mpd', label: 'Local', views: [{ id: 'albums', label: 'Albums', kind: 'items', content_types: ['album'] }] },
    { id: 'spotify', label: 'Spotify', views: [{ id: 'albums', label: 'Albums', kind: 'items', content_types: ['album'] }] },
  ];

  render(
    <MemoryRouter>
      <AppSettingsContext.Provider value={{ settings: { show_covers: false } }}>
        <LibraryOverview musicFilter="" sources={sources} />
      </AppSettingsContext.Provider>
    </MemoryRouter>,
  );

  await waitFor(() => expect(screen.getByText('Local Stories')).toBeVisible());
  expect(request).toHaveBeenCalledWith('libraryItems', { provider: 'mpd' });
  expect(request).toHaveBeenCalledWith('libraryItems', { provider: 'spotify' });
});
