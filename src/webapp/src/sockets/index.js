import { v4 as uuidv4 } from 'uuid';

import {
  PUBSUB_ENDPOINT,
  REQRES_ENDPOINT,
} from '../config';
import {
  decodeMessage,
  decodePubSubMessage,
  encodeMessage,
  preparePayload
} from './utils';

const REQUEST_TIMEOUT_MS = 15000;
const RECONNECT_MIN_MS = 1000;
const RECONNECT_MAX_MS = 10000;

let eventSocket = null;
let reconnectTimer = null;
let reconnectDelay = RECONNECT_MIN_MS;
let hasAttemptedConnection = false;
let wakeListenersAttached = false;
const eventListeners = new Set();

const currentTopics = () => (
  new Set(
    Array.from(eventListeners)
      .flatMap(({ events }) => events)
  )
);

const sendSubscription = (type, topics) => {
  if (eventSocket === null || eventSocket.readyState !== 1 || topics.length === 0) {
    return;
  }
  eventSocket.send(encodeMessage({ type, topics }));
};

const eventSocketUrl = () => {
  const url = new URL(PUBSUB_ENDPOINT, window.location.href);
  url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.toString();
};

const dispatchEvent = (message) => {
  const { type, topic, data, replay, error } = decodePubSubMessage(message);
  if (error) {
    console.error(`[Events]: ${error}`);
    return;
  }

  eventListeners.forEach(({ setState, setMeta, events }) => {
    if (!events.some(subscription => topic.startsWith(subscription))) {
      return;
    }

    if (type === 'revoke') {
      setState(state => {
        const nextState = { ...state };
        delete nextState[topic];
        return nextState;
      });
      if (setMeta) {
        setMeta(meta => {
          const nextMeta = { ...meta };
          delete nextMeta[topic];
          return nextMeta;
        });
      }
    }
    else {
      setState(state => ({ ...state, [topic]: data }));
      if (setMeta) {
        setMeta(meta => ({ ...meta, [topic]: { replay: Boolean(replay) } }));
      }
    }
  });
};

function scheduleReconnect() {
  if (reconnectTimer !== null || eventListeners.size === 0) {
    return;
  }
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectEventSocket();
  }, reconnectDelay);
  reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_MS);
}

function pruneSubscribedTopics(record, events) {
  if (!record || typeof record !== 'object') {
    return record;
  }
  let changed = false;
  const next = { ...record };
  Object.keys(next).forEach((topic) => {
    if (events.some(subscription => topic.startsWith(subscription))) {
      delete next[topic];
      changed = true;
    }
  });
  return changed ? next : record;
}

function clearSubscribedTopics() {
  eventListeners.forEach(({ setState, setMeta, events }) => {
    setState(state => pruneSubscribedTopics(state, events));
    if (setMeta) {
      setMeta(meta => pruneSubscribedTopics(meta, events));
    }
  });
}

function handleWake() {
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
    return;
  }
  if (
    eventListeners.size === 0 ||
    (eventSocket !== null && [0, 1].includes(eventSocket.readyState))
  ) {
    return;
  }
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  reconnectDelay = RECONNECT_MIN_MS;
  connectEventSocket();
}

function attachWakeListeners() {
  if (wakeListenersAttached) return;
  wakeListenersAttached = true;
  if (typeof window !== 'undefined') {
    window.addEventListener('online', handleWake);
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleWake);
  }
}

function detachWakeListeners() {
  if (!wakeListenersAttached) return;
  wakeListenersAttached = false;
  if (typeof window !== 'undefined') {
    window.removeEventListener('online', handleWake);
  }
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleWake);
  }
}

function connectEventSocket() {
  if (
    eventListeners.size === 0 ||
    (eventSocket !== null && [0, 1].includes(eventSocket.readyState))
  ) {
    return;
  }

  const socket = new WebSocket(eventSocketUrl());
  const isReconnect = hasAttemptedConnection;
  hasAttemptedConnection = true;
  eventSocket = socket;

  socket.onopen = () => {
    if (eventSocket !== socket) {
      return;
    }
    reconnectDelay = RECONNECT_MIN_MS;
    // Clear cached subscribed topics on reconnect so topics revoked while
    // offline do not linger when the server replays only active entries.
    if (isReconnect) {
      clearSubscribedTopics();
    }
    sendSubscription('subscribe', Array.from(currentTopics()));
    if (isReconnect) {
      eventListeners.forEach(({ onReconnect }) => {
        if (onReconnect) {
          onReconnect();
        }
      });
    }
  };

  socket.onmessage = ({ data }) => {
    if (eventSocket === socket) {
      dispatchEvent(data);
    }
  };

  socket.onerror = () => {
    if (eventSocket === socket && socket.readyState < 2) {
      socket.close();
    }
  };

  socket.onclose = () => {
    if (eventSocket !== socket) {
      return;
    }
    eventSocket = null;
    scheduleReconnect();
  };
}

const initSockets = ({ setState, setMeta, onReconnect, events = [] }) => {
  const previousTopics = currentTopics();
  const listener = { setState, setMeta, onReconnect, events: [...events] };
  eventListeners.add(listener);
  const addedTopics = events.filter(topic => !previousTopics.has(topic));

  attachWakeListeners();
  connectEventSocket();
  sendSubscription('subscribe', addedTopics);

  return () => {
    eventListeners.delete(listener);
    const remainingTopics = currentTopics();
    const removedTopics = events.filter(topic => !remainingTopics.has(topic));
    sendSubscription('unsubscribe', removedTopics);

    if (eventListeners.size === 0) {
      detachWakeListeners();
      hasAttemptedConnection = false;
      reconnectDelay = RECONNECT_MIN_MS;
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (eventSocket !== null) {
        const socket = eventSocket;
        eventSocket = null;
        socket.close();
      }
    }
  };
};

const socketRequest = async (_package, plugin, method, kwargs) => {
  const requestId = uuidv4();
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  const payload = preparePayload(
    requestId,
    _package,
    plugin,
    method,
    kwargs,
  );

  try {
    const response = await fetch(REQRES_ENDPOINT, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: encodeMessage(payload),
      signal: controller.signal,
    });
    const body = await response.text();

    if (!response.ok) {
      return Promise.reject(`RPC request failed with HTTP ${response.status}.`);
    }

    const { id, error, result } = decodeMessage(body);
    if (error && error.message) {
      return Promise.reject(error.message);
    }
    if (id !== requestId) {
      return Promise.reject('Received RPC response ID does not match sender ID.');
    }
    return result;
  }
  catch (error) {
    if (error && error.name === 'AbortError') {
      return Promise.reject('Request timed out');
    }
    throw error;
  }
  finally {
    clearTimeout(timeout);
  }
};

export {
  initSockets,
  socketRequest,
};
