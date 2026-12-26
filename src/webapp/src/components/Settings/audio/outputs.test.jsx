import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';

import request from '../../../utils/request';
import Outputs from './outputs';

vi.mock('../../../utils/request', () => ({
  default: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key) => key }),
}));

afterEach(() => {
  vi.clearAllMocks();
});

test('selects the active audio output radio button', async () => {
  request.mockResolvedValueOnce({
    result: {
      active_sink: 'bluez_output.1',
      sink_list: [
        { alias: 'Speakers', pulse_sink_name: 'alsa_output.0' },
        { alias: 'Headphones', pulse_sink_name: 'bluez_output.1' },
      ],
    },
  });

  render(<Outputs />);
  const headphones = await screen.findByRole('radio', { name: 'Headphones' });
  expect(headphones).toBeChecked();
});

test('stops spinning and shows an error indicator when loading outputs fails', async () => {
  const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  request.mockResolvedValueOnce({ error: 'volume plugin unavailable' });

  render(<Outputs />);
  await waitFor(() => expect(screen.queryByRole('progressbar')).not.toBeInTheDocument());
  expect(screen.getByText('⚠️')).toBeVisible();
  errorSpy.mockRestore();
});
