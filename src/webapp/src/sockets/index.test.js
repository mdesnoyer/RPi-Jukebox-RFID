import { initSockets, socketRequest } from './index';
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from 'vitest';

vi.mock('uuid', () => ({
  v4: () => 'request-id',
}));

class FakeWebSocket {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    FakeWebSocket.instances.push(this);
  }

  open() {
    this.readyState = 1;
    this.onopen();
  }

  message(message) {
    this.onmessage({ data: JSON.stringify(message) });
  }

  send(message) {
    this.sent.push(JSON.parse(message));
  }

  close() {
    this.readyState = 3;
    if (this.onclose) {
      this.onclose();
    }
  }
}

const rpcResponse = (body, options = {}) => ({
  ok: options.ok ?? true,
  status: options.status ?? 200,
  text: vi.fn().mockResolvedValue(JSON.stringify(body)),
});

describe('socketRequest', () => {
  beforeEach(() => {
    global.fetch = vi.fn();
  });

  afterEach(() => {
    vi.useRealTimers();
    delete global.fetch;
  });

  test('posts RPC requests and returns the result', async () => {
    fetch.mockResolvedValue(rpcResponse({
      id: 'request-id',
      result: 12,
    }));

    await expect(
      socketRequest('volume', 'ctrl', 'get_volume', { channel: 1 })
    ).resolves.toBe(12);

    expect(fetch).toHaveBeenCalledWith('/api/v1/rpc', expect.objectContaining({
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
    }));
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
      id: 'request-id',
      package: 'volume',
      plugin: 'ctrl',
      method: 'get_volume',
      kwargs: { channel: 1 },
    });
  });

  test('returns RPC and HTTP errors', async () => {
    fetch.mockResolvedValueOnce(rpcResponse({
      id: 'request-id',
      error: { message: 'plugin failed' },
    }));
    await expect(socketRequest('p', 'f', null, {})).rejects.toBe('plugin failed');

    fetch.mockResolvedValueOnce(rpcResponse(
      { error: 'bad request' },
      { ok: false, status: 400 },
    ));
    await expect(socketRequest('p', 'f', null, {}))
      .rejects.toBe('RPC request failed with HTTP 400.');
  });

  test('rejects mismatched response IDs', async () => {
    fetch.mockResolvedValue(rpcResponse({
      id: 'different-id',
      result: null,
    }));

    await expect(socketRequest('p', 'f', null, {}))
      .rejects.toBe('Received RPC response ID does not match sender ID.');
  });

  test('aborts requests after 15 seconds', async () => {
    vi.useFakeTimers();
    fetch.mockImplementation((url, { signal }) => (
      new Promise((resolve, reject) => {
        signal.addEventListener('abort', () => {
          const error = new Error('aborted');
          error.name = 'AbortError';
          reject(error);
        });
      })
    ));

    const request = socketRequest('p', 'f', null, {});
    const rejection = expect(request).rejects.toBe('Request timed out');
    await vi.advanceTimersByTimeAsync(15000);

    await rejection;
  });
});

describe('initSockets', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    global.WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    vi.useRealTimers();
    delete global.WebSocket;
  });

  test('subscribes, decodes events, and applies revocations', () => {
    let state = {};
    const setState = updater => {
      state = updater(state);
    };
    const cleanup = initSockets({
      events: ['player'],
      setState,
    });
    const socket = FakeWebSocket.instances[0];

    expect(socket.url).toBe('ws://localhost/api/v1/events');
    socket.open();
    expect(socket.sent).toEqual([{
      type: 'subscribe',
      topics: ['player'],
    }]);

    socket.message({
      type: 'event',
      topic: 'player.status',
      data: false,
    });
    expect(state).toEqual({ 'player.status': false });

    socket.message({
      type: 'revoke',
      topic: 'player.status',
    });
    expect(state).toEqual({});

    cleanup();
    expect(socket.sent[1]).toEqual({
      type: 'unsubscribe',
      topics: ['player'],
    });
  });

  test('reconnects with exponential delay and resubscribes', () => {
    const cleanup = initSockets({
      events: ['core', 'volume'],
      setState: vi.fn(),
    });
    const first = FakeWebSocket.instances[0];
    first.open();
    first.close();

    vi.advanceTimersByTime(999);
    expect(FakeWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(2);

    const second = FakeWebSocket.instances[1];
    second.open();
    expect(second.sent).toEqual([{
      type: 'subscribe',
      topics: ['core', 'volume'],
    }]);

    cleanup();
  });

  test('tracks replay metadata via optional setMeta and clears it on revoke and reconnect', () => {
    let state = {};
    let meta = {};
    const cleanup = initSockets({
      events: ['timers'],
      setState: updater => { state = updater(state); },
      setMeta: updater => { meta = updater(meta); },
    });
    const socket = FakeWebSocket.instances[0];
    socket.open();

    socket.message({
      type: 'event',
      topic: 'timers.timer_shutdown',
      data: { enabled: true, remaining_seconds: 3600 },
      replay: true,
    });
    expect(state['timers.timer_shutdown']).toEqual({ enabled: true, remaining_seconds: 3600 });
    expect(meta['timers.timer_shutdown']).toEqual({ replay: true });

    socket.message({
      type: 'event',
      topic: 'timers.timer_shutdown',
      data: { enabled: true, remaining_seconds: 120 },
    });
    expect(meta['timers.timer_shutdown']).toEqual({ replay: false });

    socket.close();
    window.dispatchEvent(new Event('online'));
    const reconnected = FakeWebSocket.instances[1];
    reconnected.open();
    expect(meta).toEqual({});

    reconnected.message({
      type: 'event',
      topic: 'timers.timer_shutdown',
      data: { enabled: true, remaining_seconds: 120 },
      replay: true,
    });
    expect(meta['timers.timer_shutdown']).toEqual({ replay: true });

    reconnected.message({
      type: 'revoke',
      topic: 'timers.timer_shutdown',
    });
    expect(meta).toEqual({});

    cleanup();
  });

  test('clears stale subscribed topics on reconnect and reconnects immediately on online wake', () => {
    let state = { unrelated: 'keep' };
    const setState = updater => {
      state = updater(state);
    };
    const cleanup = initSockets({
      events: ['core', 'volume'],
      setState,
    });
    const first = FakeWebSocket.instances[0];
    first.open();
    first.message({ type: 'event', topic: 'core.alert', data: 'old' });
    first.message({ type: 'event', topic: 'volume.level', data: 40 });
    first.close();

    // Even before the backoff timer fires, an 'online' event triggers immediate reconnect.
    window.dispatchEvent(new Event('online'));
    expect(FakeWebSocket.instances).toHaveLength(2);

    const second = FakeWebSocket.instances[1];
    second.open();
    // Stale subscribed topics are cleared until the server replays still-active ones.
    expect(state).toEqual({ unrelated: 'keep' });
    expect(second.sent).toEqual([{
      type: 'subscribe',
      topics: ['core', 'volume'],
    }]);

    cleanup();
  });

  test('invokes optional onReconnect only on reconnect and resets after last listener cleans up', () => {
    vi.useFakeTimers();
    const onReconnect = vi.fn();
    const cleanup = initSockets({
      events: ['timers'],
      setState: vi.fn(),
      onReconnect,
    });

    const first = FakeWebSocket.instances[0];
    first.open();
    expect(onReconnect).not.toHaveBeenCalled();

    first.close();
    vi.advanceTimersByTime(1000);
    const second = FakeWebSocket.instances[1];
    second.open();
    expect(onReconnect).toHaveBeenCalledTimes(1);

    cleanup();

    const onReconnectAfterReset = vi.fn();
    const cleanupSecond = initSockets({
      events: ['timers'],
      setState: vi.fn(),
      onReconnect: onReconnectAfterReset,
    });
    const third = FakeWebSocket.instances[2];
    third.open();
    expect(onReconnectAfterReset).not.toHaveBeenCalled();
    cleanupSecond();
  });

  test('invokes onReconnect when the initial WebSocket closes before ever opening', () => {
    vi.useFakeTimers();
    const onReconnect = vi.fn();
    const cleanup = initSockets({
      events: ['timers'],
      setState: vi.fn(),
      onReconnect,
    });

    const first = FakeWebSocket.instances[0];
    first.close();
    vi.advanceTimersByTime(1000);
    const second = FakeWebSocket.instances[1];
    second.open();
    expect(onReconnect).toHaveBeenCalledTimes(1);

    cleanup();
  });
});
