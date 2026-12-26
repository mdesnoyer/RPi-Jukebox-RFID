import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';

import PlayerContext from '../../context/player/context';
import PubSubContext from '../../context/pubsub/context';
import request from '../../utils/request';
import SeekBar from './seekbar';
import Volume from './volume';

vi.mock('../../utils/request', () => ({
  default: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key) => key }),
}));

afterEach(() => {
  vi.clearAllMocks();
});

test('SeekBar commits numeric seek time when playerstatus.elapsed is a string', () => {
  request.mockResolvedValue({ result: null });
  const { container } = render(
    <PlayerContext.Provider
      value={{
        state: {
          playerstatus: {
            title: 'Track 1',
            elapsed: '12',
            duration: '100',
          },
        },
      }}
    >
      <SeekBar />
    </PlayerContext.Provider>,
  );

  const sliderRoot = container.querySelector('.MuiSlider-root');
  sliderRoot.getBoundingClientRect = () => ({ left: 0, width: 100, top: 0, height: 20, right: 100, bottom: 20 });
  sliderRoot.setPointerCapture = vi.fn();
  sliderRoot.hasPointerCapture = () => false;
  // Clicking the exact current position (12%) commits without calling onChange,
  // exercising playFromNewTime directly against the raw playerstatus.elapsed value.
  fireEvent.pointerDown(sliderRoot, { button: 0, buttons: 1, clientX: 12, clientY: 10, pointerId: 1 });
  fireEvent.pointerUp(document, { button: 0, buttons: 0, clientX: 12, clientY: 10, pointerId: 1 });
  expect(request).toHaveBeenCalledWith('seek', { new_time: '12.000' });
});

test('Volume keeps default maxVolume when getMaxVolume fails', async () => {
  request.mockImplementation((command) => {
    if (command === 'getVolume') return Promise.resolve({ error: 'offline' });
    if (command === 'getMaxVolume') return Promise.resolve({ error: 'offline' });
    return Promise.resolve({ result: null });
  });

  render(
    <PubSubContext.Provider value={{ state: {}, setState: vi.fn() }}>
      <Volume />
    </PubSubContext.Provider>,
  );

  await waitFor(() => expect(request).toHaveBeenCalledWith('getMaxVolume'));
  const slider = screen.getByRole('slider');
  fireEvent.change(slider, { target: { value: 40 } });
  expect(slider).toHaveValue('40');
});
