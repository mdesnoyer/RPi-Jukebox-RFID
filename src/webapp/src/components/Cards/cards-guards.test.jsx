import { act, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import PubSubContext from '../../context/pubsub/context';
import request from '../../utils/request';
import OptionsSelector from './controls/options-selector';
import SelectedSingle from './controls/actions/play-music/selected-single';
import CardsRegister from './register';

vi.mock('../../utils/request', () => ({
  default: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock('./form', () => ({
  default: ({ cardId }) => <div data-testid="card-id">{cardId || ''}</div>,
}));

afterEach(() => {
  vi.clearAllMocks();
});

test('CardsRegister does not let a replayed rfid.card_id overwrite registerCard.cardId', () => {
  const { rerender } = render(
    <MemoryRouter initialEntries={[{ pathname: '/cards/register', state: { registerCard: { cardId: 'card-42' } } }]}>
      <PubSubContext.Provider value={{ state: {}, setState: vi.fn() }}>
        <CardsRegister />
      </PubSubContext.Provider>
    </MemoryRouter>,
  );
  expect(screen.getByTestId('card-id')).toHaveTextContent('card-42');

  rerender(
    <MemoryRouter initialEntries={[{ pathname: '/cards/register', state: { registerCard: { cardId: 'card-42' } } }]}>
      <PubSubContext.Provider value={{ state: { 'rfid.card_id': 'stale-card' }, setState: vi.fn() }}>
        <CardsRegister />
      </PubSubContext.Provider>
    </MemoryRouter>,
  );
  expect(screen.getByTestId('card-id')).toHaveTextContent('card-42');
});

test('CardsRegister accepts re-swiping the previously swiped card after clearing on mount', async () => {
  let pushState;
  const Harness = () => {
    const [state, setState] = useState({ 'rfid.card_id': 'card-1' });
    pushState = setState;
    return (
      <MemoryRouter initialEntries={['/cards/register']}>
        <PubSubContext.Provider value={{ state, setState }}>
          <CardsRegister />
        </PubSubContext.Provider>
      </MemoryRouter>
    );
  };
  render(<Harness />);
  expect(screen.getByTestId('card-id')).toHaveTextContent('');

  await act(async () => {
    pushState(prev => ({ ...prev, 'rfid.card_id': 'card-1' }));
  });
  expect(screen.getByTestId('card-id')).toHaveTextContent('card-1');
});

test('OptionsSelector writes default option into card args on mount when unset', async () => {
  const onChange = vi.fn();
  render(
    <OptionsSelector
      actionData={{ action: 'audio', command: { name: 'shuffle', args: {} } }}
      actionType="audio_shuffle"
      handleActionDataChange={onChange}
      optionLabel="shuffle"
      options={[
        { labelKey: 'toggle', value: 'toggle' },
        { labelKey: 'enable', value: 'enable' },
      ]}
    />,
  );

  await waitFor(() => expect(onChange).toHaveBeenCalledWith('audio', 'shuffle', { option: 'toggle' }));
});

test('SelectedSingle renders error message instead of crashing when song was deleted', async () => {
  request.mockResolvedValueOnce({ result: [] });
  render(<SelectedSingle values={['deleted/song.mp3', 'mpd']} />);

  expect(await screen.findByText('cards.controls.actions.play-music.loading-song-error')).toBeVisible();
});
