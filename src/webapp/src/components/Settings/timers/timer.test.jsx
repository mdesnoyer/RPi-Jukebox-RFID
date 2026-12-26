import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  afterEach,
  beforeEach,
  expect,
  test,
  vi,
} from 'vitest';

import PubSubContext from '../../../context/pubsub/context';
import PubSubProvider from '../../../context/pubsub';
import request from '../../../utils/request';
import Timer, { useTimer } from './timer';


vi.mock('../../../utils/request', () => ({
  default: vi.fn(),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: key => ({
      'settings.timers.shutdown.title': 'Shut Down',
      'settings.timers.shutdown.label': 'Shutdown timer',
      'settings.timers.ended': 'Done',
      'settings.timers.set': 'Set timer',
      'settings.timers.cancel': 'Cancel',
    })[key] || key,
  }),
}));

const provider = (state, child) => (
  <PubSubContext.Provider value={{ state, setState: vi.fn() }}>
    {child}
  </PubSubContext.Provider>
);

const deferred = () => {
  let resolve;
  const promise = new Promise(promiseResolve => {
    resolve = promiseResolve;
  });
  return { promise, resolve };
};

beforeEach(() => {
  request.mockReset();
  request.mockResolvedValue({
    result: {
      enabled: false,
      remaining_seconds: 0,
    },
  });
});

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

test('uses RPC initially and publisher events for remote restart and cancel', async () => {
  request.mockResolvedValueOnce({
    result: {
      enabled: true,
      remaining_seconds: 60,
    },
  });
  const { rerender } = render(provider({}, <Timer type="shutdown" />));

  expect(await screen.findByText('1:00')).toBeVisible();

  rerender(provider({
    'timers.timer_shutdown': {
      enabled: true,
      remaining_seconds: 120,
    },
  }, <Timer type="shutdown" />));
  expect(await screen.findByText('2:00')).toBeVisible();

  rerender(provider({
    'timers.timer_shutdown': {
      enabled: false,
      remaining_seconds: 0,
    },
  }, <Timer type="shutdown" />));
  expect(await screen.findByRole('button', { name: 'Set timer' })).toBeVisible();
});

test('does not let a late RPC fallback overwrite publisher state', async () => {
  const rpc = deferred();
  request.mockReturnValueOnce(rpc.promise);
  const { rerender } = render(provider({}, <Timer type="shutdown" />));

  rerender(provider({
    'timers.timer_shutdown': {
      enabled: true,
      remaining_seconds: 300,
    },
  }, <Timer type="shutdown" />));
  expect(await screen.findByText('5:00')).toBeVisible();

  await act(async () => {
    rpc.resolve({
      result: {
        enabled: false,
        remaining_seconds: 0,
      },
    });
    await rpc.promise;
  });

  expect(screen.getByText('5:00')).toBeVisible();
});

test('local countdown expiry does not cancel the backend timer', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  request.mockResolvedValueOnce({
    result: {
      enabled: true,
      remaining_seconds: 1,
    },
  });
  render(provider({
    'timers.timer_shutdown': {
      enabled: true,
      remaining_seconds: 1,
    },
  }, <Timer type="shutdown" />));

  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    vi.advanceTimersByTime(1500);
  });

  expect(screen.getByText('Done')).toBeVisible();
  expect(request).not.toHaveBeenCalledWith('timer_shutdown.cancel');
});

const HookHarness = () => {
  const timer = useTimer('shutdown');
  return (
    <>
      <button onClick={() => timer.setTimer(300)}>Start</button>
      <button onClick={timer.cancelTimer}>Cancel timer</button>
    </>
  );
};

test('start relies on backend restart defaults without cancelling first', async () => {
  const user = userEvent.setup();
  render(provider({}, <HookHarness />));
  await waitFor(() => (
    expect(request).toHaveBeenCalledWith('timer_shutdown.get_state')
  ));
  request.mockClear();

  await user.click(screen.getByRole('button', { name: 'Start' }));

  expect(request).toHaveBeenCalledWith(
    'timer_shutdown',
    { wait_seconds: 300 },
  );
  expect(request).not.toHaveBeenCalledWith('timer_shutdown.cancel');
});

test('applies fresher initial RPC reply over a stale cached snapshot present on mount', async () => {
  const rpc = deferred();
  request.mockReturnValueOnce(rpc.promise);
  render(provider({
    'timers.timer_shutdown': {
      enabled: true,
      remaining_seconds: 3600,
    },
  }, <Timer type="shutdown" />));

  await act(async () => {
    rpc.resolve({
      result: {
        enabled: true,
        remaining_seconds: 600,
      },
    });
    await rpc.promise;
  });

  expect(await screen.findByText('10:00')).toBeVisible();
});

test('applies fresher initial RPC reply when stale snapshot replays asynchronously mid-flight', async () => {
  const rpc = deferred();
  request.mockReturnValueOnce(rpc.promise);
  const { rerender } = render(provider({}, <Timer type="shutdown" />));

  rerender(provider({
    'timers.timer_shutdown': {
      enabled: true,
      remaining_seconds: 3600,
    },
  }, <Timer type="shutdown" />));

  await act(async () => {
    rpc.resolve({
      result: {
        enabled: true,
        remaining_seconds: 600,
      },
    });
    await rpc.promise;
  });

  expect(await screen.findByText('10:00')).toBeVisible();
});

test('keeps fresher RPC reply across reconnect clear and stale snapshot replay in either order', async () => {
  const rpcInitial = deferred();
  const rpcReconnect = deferred();
  const rpcReconnectLateReplay = deferred();
  request
    .mockReturnValueOnce(rpcInitial.promise)
    .mockReturnValueOnce(rpcReconnect.promise)
    .mockReturnValueOnce(rpcReconnectLateReplay.promise);

  const { rerender } = render(provider({
    'timers.timer_shutdown': { enabled: true, remaining_seconds: 3600 },
  }, <Timer type="shutdown" />));

  await act(async () => {
    rpcInitial.resolve({ result: { enabled: true, remaining_seconds: 600 } });
    await rpcInitial.promise;
  });
  expect(screen.getByText('10:00')).toBeVisible();

  // Reconnect clears topic; stale snapshot arrives before get_state resolves.
  rerender(provider({}, <Timer type="shutdown" />));
  rerender(provider({
    'timers.timer_shutdown': { enabled: true, remaining_seconds: 3600 },
  }, <Timer type="shutdown" />));
  await act(async () => {
    rpcReconnect.resolve({ result: { enabled: true, remaining_seconds: 580 } });
    await rpcReconnect.promise;
  });
  expect(screen.getByText('9:40')).toBeVisible();

  // Reconnect clears topic; get_state resolves before stale duplicate snapshot arrives.
  rerender(provider({}, <Timer type="shutdown" />));
  await act(async () => {
    rpcReconnectLateReplay.resolve({ result: { enabled: true, remaining_seconds: 560 } });
    await rpcReconnectLateReplay.promise;
  });
  rerender(provider({
    'timers.timer_shutdown': { enabled: true, remaining_seconds: 3600 },
  }, <Timer type="shutdown" />));
  expect(screen.getByText('9:20')).toBeVisible();

  // Subsequent genuine remote restart still updates the countdown.
  rerender(provider({
    'timers.timer_shutdown': { enabled: true, remaining_seconds: 120 },
  }, <Timer type="shutdown" />));
  expect(await screen.findByText('2:00')).toBeVisible();
});

test('does not let a late RPC overwrite a concurrent remote cancel', async () => {
  const rpc = deferred();
  request.mockReturnValueOnce(rpc.promise);
  const { rerender } = render(provider({}, <Timer type="shutdown" />));

  rerender(provider({
    'timers.timer_shutdown': { enabled: false, remaining_seconds: 0 },
  }, <Timer type="shutdown" />));

  await act(async () => {
    rpc.resolve({ result: { enabled: true, remaining_seconds: 600 } });
    await rpc.promise;
  });

  expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
});

test('keeps fresher RPC reply when initial or post-reconnect stale snapshot arrives afterward', async () => {
  const rpc1 = deferred();
  const rpc2 = deferred();
  request
    .mockReturnValueOnce(rpc1.promise)
    .mockReturnValueOnce(rpc2.promise);

  const { rerender } = render(provider({}, <Timer type="shutdown" />));
  await act(async () => {
    rpc1.resolve({
      result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
    });
    await rpc1.promise;
  });
  expect(screen.getByText('10:00')).toBeVisible();

  // Initial WS subscribe replay arrives after get_state resolved.
  rerender(provider({
    'timers.timer_shutdown': {
      enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600,
    },
  }, <Timer type="shutdown" />));
  expect(screen.getByText('10:00')).toBeVisible();

  // Reconnect clear followed by a different stale cached snapshot (1800s) after RPC (580s).
  rerender(provider({}, <Timer type="shutdown" />));
  await act(async () => {
    rpc2.resolve({
      result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 580 },
    });
    await rpc2.promise;
  });
  rerender(provider({
    'timers.timer_shutdown': {
      enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 1800,
    },
  }, <Timer type="shutdown" />));
  expect(screen.getByText('9:40')).toBeVisible();
});

test('applies fresher fadeout RPC across fadeout_started transition during reconnect replay', async () => {
  const rpc1 = deferred();
  const rpc2 = deferred();
  request
    .mockReturnValueOnce(rpc1.promise)
    .mockReturnValueOnce(rpc2.promise);
  const stale = {
    enabled: true,
    type: 'VolumeFadoutAndShutdown',
    total_duration: 3600,
    fadeout_started: false,
    remaining_seconds: 3600,
  };
  const { rerender } = render(provider({
    'timers.timer_fade_volume': stale,
  }, <Timer type="fade-volume" />));

  await act(async () => {
    rpc1.resolve({ result: { ...stale, remaining_seconds: 120 } });
    await rpc1.promise;
  });
  rerender(provider({}, <Timer type="fade-volume" />));
  rerender(provider({ 'timers.timer_fade_volume': { ...stale } }, <Timer type="fade-volume" />));
  await act(async () => {
    rpc2.resolve({ result: { ...stale, fadeout_started: true, remaining_seconds: 60 } });
    await rpc2.promise;
  });
  expect(screen.getByText('1:00')).toBeVisible();
});

test('distinguishes explicit replay snapshots from live remote restarts to the same duration', async () => {
  const rpc1 = deferred();
  request.mockReturnValueOnce(rpc1.promise);
  const wrap = (state, eventMeta) => (
    <PubSubContext.Provider value={{ state, eventMeta, setState: vi.fn() }}>
      <Timer type="shutdown" />
    </PubSubContext.Provider>
  );

  const { rerender } = render(wrap({}, {}));
  await act(async () => {
    rpc1.resolve({
      result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
    });
    await rpc1.promise;
  });
  expect(screen.getByText('10:00')).toBeVisible();

  // Explicit replay is ignored.
  rerender(wrap(
    { 'timers.timer_shutdown': { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 } },
    { 'timers.timer_shutdown': { replay: true } },
  ));
  expect(screen.getByText('10:00')).toBeVisible();

  // Explicit live event restarting the exact same 3600s duration is applied.
  rerender(wrap(
    { 'timers.timer_shutdown': { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 } },
    { 'timers.timer_shutdown': { replay: false } },
  ));
  expect(screen.getByText('1:00:00')).toBeVisible();
});

class FakeEventSocket {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    FakeEventSocket.instances.push(this);
  }

  open() {
    this.readyState = 1;
    if (this.onopen) {
      this.onopen();
    }
  }

  message(payload) {
    if (this.onmessage) {
      this.onmessage({ data: JSON.stringify(payload) });
    }
  }

  send(payload) {
    this.sent.push(JSON.parse(payload));
  }

  close() {
    this.readyState = 3;
    if (this.onclose) {
      this.onclose();
    }
  }
}

const withFakeWebSocket = async (fn) => {
  const OriginalWebSocket = global.WebSocket;
  FakeEventSocket.instances = [];
  global.WebSocket = FakeEventSocket;
  try {
    await fn();
  }
  finally {
    global.WebSocket = OriginalWebSocket;
  }
};

test('refetches and applies offline cancel on reconnect via PubSubProvider even without topic clear', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const first = FakeEventSocket.instances[0];
    act(() => {
      first.open();
      first.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      initial.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
      });
      await initial.promise;
    });
    expect(screen.getByText('10:00')).toBeVisible();

    act(() => {
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    act(() => {
      second.open();
    });
    act(() => {
      second.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: false, remaining_seconds: 0 },
        replay: true,
      });
    });
    await act(async () => {
      afterReconnect.resolve({
        result: { enabled: false, remaining_seconds: 0 },
      });
      await afterReconnect.promise;
    });

    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches changed replay when initial get_state resolves before WebSocket opens', async () => {
  await withFakeWebSocket(async () => {
    const initial = deferred();
    const refreshed = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(refreshed.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    await act(async () => {
      initial.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await initial.promise;
    });
    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();

    const socket = FakeEventSocket.instances[0];
    act(() => {
      socket.open();
      socket.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    expect(screen.queryByText('1:00:00')).not.toBeInTheDocument();

    await act(async () => {
      refreshed.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3500 },
      });
      await refreshed.promise;
    });

    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches on reconnect when EventBroker cache had no timer entry before disconnect', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const first = FakeEventSocket.instances[0];
    act(() => {
      first.open();
    });
    await act(async () => {
      initial.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await initial.promise;
    });
    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();

    act(() => {
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    act(() => {
      second.open();
    });
    act(() => {
      second.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      afterReconnect.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3500 },
      });
      await afterReconnect.promise;
    });

    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches when reconnect onopen and replay onmessage are batched in one render', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const first = FakeEventSocket.instances[0];
    act(() => {
      first.open();
      first.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      initial.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
      });
      await initial.promise;
    });
    expect(screen.getByText('10:00')).toBeVisible();

    act(() => {
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    // Batch onopen and replay onmessage inside a single act() so intermediate undefined is never flushed.
    act(() => {
      second.open();
      second.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: false, remaining_seconds: 0 },
        replay: true,
      });
    });
    await act(async () => {
      afterReconnect.resolve({
        result: { enabled: false, remaining_seconds: 0 },
      });
      await afterReconnect.promise;
    });

    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('handles same-duration offline restart on batched reconnect, ignores stale replay, and applies live fadeout', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="fade-volume" />
      </PubSubProvider>,
    );
    const first = FakeEventSocket.instances[0];
    const baseSnapshot = {
      enabled: true,
      type: 'VolumeFadoutAndShutdown',
      total_duration: 3600,
      fadeout_started: false,
      remaining_seconds: 3600,
    };
    act(() => {
      first.open();
      first.message({
        type: 'event',
        topic: 'timers.timer_fade_volume',
        data: baseSnapshot,
        replay: true,
      });
    });
    await act(async () => {
      initial.resolve({ result: { ...baseSnapshot, remaining_seconds: 600 } });
      await initial.promise;
    });
    expect(screen.getByText('10:00')).toBeVisible();

    // Reconnect where timer was restarted offline to the exact same 3600s duration.
    act(() => {
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    act(() => {
      second.open();
      second.message({
        type: 'event',
        topic: 'timers.timer_fade_volume',
        data: { ...baseSnapshot },
        replay: true,
      });
    });
    await act(async () => {
      afterReconnect.resolve({ result: { ...baseSnapshot, remaining_seconds: 3500 } });
      await afterReconnect.promise;
    });
    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);

    // A stale replay afterward does not overwrite 58:20 or trigger an extra fetch.
    act(() => {
      second.message({
        type: 'event',
        topic: 'timers.timer_fade_volume',
        data: { ...baseSnapshot },
        replay: true,
      });
    });
    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);

    // A live event transitioning fadeout_started false -> true applies immediately without refetching.
    act(() => {
      second.message({
        type: 'event',
        topic: 'timers.timer_fade_volume',
        data: { ...baseSnapshot, fadeout_started: true, remaining_seconds: 45 },
      });
    });
    expect(screen.getByText('0:45')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);

    // A live event restarting to the exact same 3600s duration applies immediately.
    act(() => {
      second.message({
        type: 'event',
        topic: 'timers.timer_fade_volume',
        data: { ...baseSnapshot, fadeout_started: false, remaining_seconds: 3600 },
      });
    });
    expect(screen.getByText('1:00:00')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('reconnect without a new message does not replay a prior live update and still refetches', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    vi.setSystemTime(0);
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const first = FakeEventSocket.instances[0];
    act(() => {
      first.open();
    });
    await act(async () => {
      initial.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await initial.promise;
    });

    // Live start of 120s timer.
    act(() => {
      first.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 120, remaining_seconds: 120 },
      });
    });
    expect(screen.getByText('2:00')).toBeVisible();

    // Advance 10s, disconnect, and reconnect without any replay message.
    act(() => {
      vi.advanceTimersByTime(10000);
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    act(() => {
      second.open();
    });
    // Must not reset back to 2:00 from the prior live event.
    expect(screen.queryByText('2:00')).not.toBeInTheDocument();

    await act(async () => {
      afterReconnect.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 120, remaining_seconds: 109 },
      });
      await afterReconnect.promise;
    });
    expect(screen.getByText('1:49')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches when an explicit replay disagrees with applied state without connectionVersion', async () => {
  const rpc1 = deferred();
  const rpc2 = deferred();
  request
    .mockReturnValueOnce(rpc1.promise)
    .mockReturnValueOnce(rpc2.promise);
  const wrap = (state, eventMeta) => (
    <PubSubContext.Provider value={{ state, eventMeta, setState: vi.fn() }}>
      <Timer type="shutdown" />
    </PubSubContext.Provider>
  );

  const { rerender } = render(wrap({}, {}));
  await act(async () => {
    rpc1.resolve({
      result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
    });
    await rpc1.promise;
  });
  expect(screen.getByText('10:00')).toBeVisible();

  rerender(wrap(
    { 'timers.timer_shutdown': { enabled: false, remaining_seconds: 0 } },
    { 'timers.timer_shutdown': { replay: true } },
  ));
  await act(async () => {
    rpc2.resolve({ result: { enabled: false, remaining_seconds: 0 } });
    await rpc2.promise;
  });
  expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
  expect(request).toHaveBeenCalledTimes(2);
});

test('refetches when an explicit replay arrives while initial get_state is in flight and disagrees', async () => {
  await withFakeWebSocket(async () => {
    const initial = deferred();
    const refreshed = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(refreshed.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const socket = FakeEventSocket.instances[0];
    act(() => {
      socket.open();
      socket.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });

    await act(async () => {
      initial.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await initial.promise;
    });
    expect(request).toHaveBeenCalledTimes(2);

    await act(async () => {
      refreshed.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3500 },
      });
      await refreshed.promise;
    });
    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches once when an explicit replay disagrees with an in-flight reconnect get_state', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const r1 = deferred();
    const r2 = deferred();
    const r3 = deferred();
    const r4 = deferred();
    const r5 = deferred();
    request
      .mockReturnValueOnce(r1.promise)
      .mockReturnValueOnce(r2.promise)
      .mockReturnValueOnce(r3.promise)
      .mockReturnValueOnce(r4.promise)
      .mockReturnValueOnce(r5.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const ws1 = FakeEventSocket.instances[0];
    act(() => {
      ws1.open();
    });
    await act(async () => {
      r1.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await r1.promise;
    });

    // Reconnect: replay reports active timer while r2 is in flight, then stale r2 resolves disabled.
    act(() => {
      ws1.close();
      vi.advanceTimersByTime(1000);
    });
    const ws2 = FakeEventSocket.instances[1];
    act(() => {
      ws2.open();
    });
    expect(request).toHaveBeenCalledTimes(2);
    act(() => {
      ws2.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      r2.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await r2.promise;
    });
    expect(request).toHaveBeenCalledTimes(3);
    await act(async () => {
      r3.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3500 },
      });
      await r3.promise;
    });
    expect(screen.getByText('58:20')).toBeVisible();

    // Second reconnect: replay reports cancel while r4 is in flight, then stale r4 resolves active.
    act(() => {
      ws2.close();
      vi.advanceTimersByTime(1000);
    });
    const ws3 = FakeEventSocket.instances[2];
    act(() => {
      ws3.open();
    });
    expect(request).toHaveBeenCalledTimes(4);
    act(() => {
      ws3.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: false, remaining_seconds: 0 },
        replay: true,
      });
    });
    await act(async () => {
      r4.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3490 },
      });
      await r4.promise;
    });
    expect(request).toHaveBeenCalledTimes(5);
    await act(async () => {
      r5.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await r5.promise;
    });
    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
    expect(request).toHaveBeenCalledTimes(5);
    unmount();
  });
});

test('does not loop when follow-up get_state still disagrees with an earlier replay', async () => {
  await withFakeWebSocket(async () => {
    const initial = deferred();
    const followUp = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(followUp.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const socket = FakeEventSocket.instances[0];
    act(() => {
      socket.open();
      socket.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      initial.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await initial.promise;
    });
    expect(request).toHaveBeenCalledTimes(2);
    await act(async () => {
      followUp.resolve({ result: { enabled: false, remaining_seconds: 0 } });
      await followUp.promise;
    });
    expect(screen.getByRole('button', { name: 'Set timer' })).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('refetches instead of displaying stale replay after initial get_state fails', async () => {
  await withFakeWebSocket(async () => {
    const initial = deferred();
    const refreshed = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(refreshed.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    await act(async () => {
      initial.resolve({ error: 'HTTP 502' });
      await initial.promise;
    });

    const socket = FakeEventSocket.instances[0];
    act(() => {
      socket.open();
      socket.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    expect(screen.queryByText('1:00:00')).not.toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(2);

    await act(async () => {
      refreshed.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
      });
      await refreshed.promise;
    });
    expect(screen.getByText('10:00')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('retries once when initial get_state fails after a mid-flight replay and stops if retry fails', async () => {
  await withFakeWebSocket(async () => {
    const initial = deferred();
    const retry = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(retry.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    const socket = FakeEventSocket.instances[0];
    act(() => {
      socket.open();
      socket.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    await act(async () => {
      initial.resolve({ error: 'HTTP 502' });
      await initial.promise;
    });
    expect(request).toHaveBeenCalledTimes(2);

    await act(async () => {
      retry.resolve({ error: 'HTTP 503' });
      await retry.promise;
    });
    expect(request).toHaveBeenCalledTimes(2);
    expect(screen.getByText('⚠️')).toBeVisible();
    unmount();
  });
});

test('refetches when initial WebSocket closes before opening and second socket opens with same-duration replay', async () => {
  await withFakeWebSocket(async () => {
    vi.useFakeTimers();
    const initial = deferred();
    const afterReconnect = deferred();
    request
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(afterReconnect.promise);

    const { unmount } = render(
      <PubSubProvider>
        <Timer type="shutdown" />
      </PubSubProvider>,
    );
    await act(async () => {
      initial.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
      });
      await initial.promise;
    });

    const first = FakeEventSocket.instances[0];
    act(() => {
      first.close();
      vi.advanceTimersByTime(1000);
    });
    const second = FakeEventSocket.instances[1];
    act(() => {
      second.open();
      second.message({
        type: 'event',
        topic: 'timers.timer_shutdown',
        data: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 },
        replay: true,
      });
    });
    expect(request).toHaveBeenCalledTimes(2);

    await act(async () => {
      afterReconnect.resolve({
        result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3500 },
      });
      await afterReconnect.promise;
    });
    expect(screen.getByText('58:20')).toBeVisible();
    expect(request).toHaveBeenCalledTimes(2);
    unmount();
  });
});

test('does not let an explicit replay clear live-event precedence over an older in-flight get_state', async () => {
  const initial = deferred();
  request.mockReturnValueOnce(initial.promise);
  const wrap = (state, eventMeta) => (
    <PubSubContext.Provider value={{ state, eventMeta, setState: vi.fn() }}>
      <Timer type="shutdown" />
    </PubSubContext.Provider>
  );

  const { rerender } = render(wrap({}, {}));
  rerender(wrap(
    { 'timers.timer_shutdown': { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 } },
    { 'timers.timer_shutdown': { replay: false } },
  ));
  expect(screen.getByText('1:00:00')).toBeVisible();

  rerender(wrap(
    { 'timers.timer_shutdown': { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 3600 } },
    { 'timers.timer_shutdown': { replay: true } },
  ));
  await act(async () => {
    initial.resolve({
      result: { enabled: true, type: 'GenericTimerClass', wait_seconds: 3600, remaining_seconds: 600 },
    });
    await initial.promise;
  });

  expect(screen.getByText('1:00:00')).toBeVisible();
  expect(request).toHaveBeenCalledTimes(1);
});
