import {
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Box, ListItem, ListItemText, Typography } from '@mui/material';
import { Countdown } from '../../general';
import PubSubContext from '../../../context/pubsub/context';
import SetTimerDialog from './set-timer-dialog';
import request from '../../../utils/request';

const configuredDuration = (snapshot) => {
  if (typeof snapshot?.total_duration === 'number') {
    return snapshot.total_duration;
  }
  if (typeof snapshot?.wait_seconds === 'number') {
    return snapshot.wait_seconds;
  }
  return null;
};

const isSameTimerSnapshot = (first, second) => (
  first?.enabled === second?.enabled &&
  (first?.running ?? true) === (second?.running ?? true) &&
  first?.type === second?.type &&
  first?.wait_seconds === second?.wait_seconds &&
  first?.total_duration === second?.total_duration &&
  first?.fadeout_started === second?.fadeout_started &&
  first?.remaining_seconds === second?.remaining_seconds
);

const hasSameConfiguredDuration = (first, second) => {
  const firstDuration = configuredDuration(first);
  return firstDuration !== null && firstDuration === configuredDuration(second);
};

const isFresherSameRunRpc = (published, rpc) => (
  published?.enabled === true &&
  rpc?.enabled === true &&
  (published?.running ?? true) === true &&
  (rpc?.running ?? true) === true &&
  published?.type === rpc?.type &&
  published?.wait_seconds === rpc?.wait_seconds &&
  published?.total_duration === rpc?.total_duration &&
  (!published?.fadeout_started || Boolean(rpc?.fadeout_started)) &&
  typeof published?.remaining_seconds === 'number' &&
  typeof rpc?.remaining_seconds === 'number' &&
  rpc.remaining_seconds <= published.remaining_seconds
);

const isReplayCompatible = (replay, status) => (
  status !== undefined &&
  (isSameTimerSnapshot(replay, status) || isFresherSameRunRpc(replay, status))
);

// Custom hook to manage timer state and logic
const useTimer = (type) => {
  const pluginName = `timer_${type.replace('-', '_')}`;
  const topic = `timers.${pluginName}`;
  const {
    state: publisherState = {},
    eventMeta,
    connectionVersion = 0,
  } = useContext(PubSubContext);
  const publishedStatus = publisherState[topic];
  const publishedReplay = eventMeta?.[topic]?.replay;
  const publisherVersion = useRef(0);
  const hasPublishedState = useRef(false);
  const lastPublishedStatus = useRef(undefined);
  const lastPublishedWasLive = useRef(false);
  const lastSeenPublishedStatus = useRef(undefined);
  const lastSeenPublishedReplay = useRef(undefined);
  const lastConnectionVersion = useRef(connectionVersion);
  const hasProcessedInitial = useRef(false);
  const latestAppliedStatus = useRef(undefined);
  const awaitingSnapshot = useRef(publishedStatus === undefined);
  const rpcSinceLastClear = useRef(false);
  const rpcInFlight = useRef(false);
  const rpcRequestedAtVersion = useRef(0);
  const pendingReplay = useRef(null);
  const requestSeq = useRef(0);
  const isMounted = useRef(true);
  const [timerState, setTimerState] = useState({
    error: null,
    enabled: false,
    isLoading: true,
    status: { enabled: false },
    waitSeconds: 0,
    running: true,
    revision: 0,
  });

  useEffect(() => {
    isMounted.current = true;
    return () => {
      isMounted.current = false;
    };
  }, []);

  const applyTimerStatus = useCallback((timerStatus) => {
    latestAppliedStatus.current = timerStatus;
    setTimerState(prev => ({
      ...prev,
      status: timerStatus,
      enabled: timerStatus?.enabled ?? false,
      running: timerStatus?.running ?? true,
      error: null,
      isLoading: false,
      revision: prev.revision + 1,
    }));
  }, []);

  const fetchTimerStatus = useCallback(async function fetchStatus() {
    const seq = requestSeq.current + 1;
    requestSeq.current = seq;
    const requestedAtVersion = publisherVersion.current;
    pendingReplay.current = null;
    rpcInFlight.current = true;
    rpcRequestedAtVersion.current = requestedAtVersion;
    let timerStatus;
    let error;
    try {
      ({ result: timerStatus, error } = await request(
        `${pluginName}.get_state`,
      ));
    }
    finally {
      if (requestSeq.current === seq) {
        rpcInFlight.current = false;
      }
    }
    if (!isMounted.current || requestSeq.current !== seq) {
      return;
    }
    const replayWhileInFlight = pendingReplay.current;
    pendingReplay.current = null;
    if (error) {
      if (replayWhileInFlight !== null) {
        await fetchStatus();
        return;
      }
      setTimerState(prev => ({
        ...prev,
        error,
        isLoading: false,
      }));
      return;
    }
    const noNewEvent = publisherVersion.current === requestedAtVersion;
    if (
      replayWhileInFlight !== null &&
      noNewEvent &&
      !isReplayCompatible(replayWhileInFlight, timerStatus)
    ) {
      await fetchStatus();
      return;
    }
    const published = lastPublishedStatus.current;
    const fresherSameRun = (
      !lastPublishedWasLive.current &&
      published !== undefined &&
      isFresherSameRunRpc(published, timerStatus)
    );
    if (noNewEvent || fresherSameRun) {
      rpcSinceLastClear.current = true;
      applyTimerStatus(timerStatus);
    }
  }, [applyTimerStatus, pluginName]);

  const cancelTimer = async () => {
    const { error } = await request(`${pluginName}.cancel`);
    if (error) {
      setTimerState(prev => ({ ...prev, error }));
      return;
    }
    await fetchTimerStatus();
  };

  const setTimer = async (wait_seconds) => {
    if (wait_seconds <= 0) {
      return;
    }
    const { error } = await request(pluginName, { wait_seconds });
    if (error) {
      setTimerState(prev => ({ ...prev, error }));
      return;
    }
    await fetchTimerStatus();
  };

  const setWaitSeconds = (seconds) => {
    setTimerState(prev => ({ ...prev, waitSeconds: seconds }));
  };

  // Process any cached publisher snapshot before issuing the initial get_state
  // request. On socket reconnect, refetch via get_state even when the topic was
  // never cleared, never cached, or batched with its replay message. For explicit
  // EventBroker replays, keep fresher same-run RPC countdowns and refetch when a
  // replay disagrees with the latest applied state (e.g. initial get_state beat
  // ws.onopen), while applying live (replay: false) updates immediately.
  useEffect(() => {
    const isInitial = !hasProcessedInitial.current;
    const reconnected = connectionVersion !== lastConnectionVersion.current;
    const statusChanged = (
      isInitial ||
      publishedStatus !== lastSeenPublishedStatus.current ||
      publishedReplay !== lastSeenPublishedReplay.current
    );
    hasProcessedInitial.current = true;
    lastConnectionVersion.current = connectionVersion;
    lastSeenPublishedStatus.current = publishedStatus;
    lastSeenPublishedReplay.current = publishedReplay;

    let shouldFetch = reconnected;
    if (reconnected) {
      awaitingSnapshot.current = true;
      rpcSinceLastClear.current = false;
      lastPublishedWasLive.current = false;
      pendingReplay.current = null;
    }

    if (statusChanged) {
      if (publishedStatus === undefined) {
        if (hasPublishedState.current) {
          awaitingSnapshot.current = true;
          rpcSinceLastClear.current = false;
          pendingReplay.current = null;
          shouldFetch = true;
        }
      }
      else {
        const isExplicitReplay = publishedReplay === true;
        const isExplicitLive = publishedReplay === false;
        const wasAwaitingSnapshot = awaitingSnapshot.current;
        const previousPublished = lastPublishedStatus.current;

        awaitingSnapshot.current = false;
        hasPublishedState.current = true;

        if (isExplicitReplay) {
          const freshRpcInFlight = (
            rpcInFlight.current &&
            rpcRequestedAtVersion.current === publisherVersion.current
          );
          if (!shouldFetch) {
            if (freshRpcInFlight) {
              pendingReplay.current = publishedStatus;
            }
            else if (!isInitial && !isReplayCompatible(publishedStatus, latestAppliedStatus.current)) {
              shouldFetch = true;
            }
          }
        }
        else {
          lastPublishedStatus.current = publishedStatus;
          lastPublishedWasLive.current = isExplicitLive;
          const isDuplicateReconnectReplay = (
            !isExplicitLive &&
            wasAwaitingSnapshot &&
            latestAppliedStatus.current !== undefined &&
            isSameTimerSnapshot(publishedStatus, previousPublished) &&
            isFresherSameRunRpc(publishedStatus, latestAppliedStatus.current)
          );
          const isStaleInitialOrReconnectReplay = (
            !isExplicitLive &&
            wasAwaitingSnapshot &&
            rpcSinceLastClear.current &&
            latestAppliedStatus.current !== undefined &&
            isFresherSameRunRpc(publishedStatus, latestAppliedStatus.current) &&
            hasSameConfiguredDuration(publishedStatus, latestAppliedStatus.current)
          );
          if (!isDuplicateReconnectReplay && !isStaleInitialOrReconnectReplay) {
            publisherVersion.current += 1;
            rpcSinceLastClear.current = false;
            pendingReplay.current = null;
            applyTimerStatus(publishedStatus);
          }
        }
      }
    }

    if (shouldFetch) {
      fetchTimerStatus();
    }
  }, [applyTimerStatus, connectionVersion, fetchTimerStatus, publishedReplay, publishedStatus]);

  useEffect(() => {
    fetchTimerStatus();
  }, [fetchTimerStatus]);

  return {
    ...timerState,
    setTimer,
    cancelTimer,
    setWaitSeconds
  };
};

// Separate component for timer actions
const TimerActions = ({ enabled, running, status, revision, error, isLoading, type, onSetTimer, onCancelTimer, waitSeconds, onSetWaitSeconds }) => {
  const { t } = useTranslation();

  return (
    <Box sx={{ alignItems: 'center', display: 'flex', flexShrink: 0 }}>
      {enabled && running && (
        <Countdown
          seconds={status.remaining_seconds}
          resetKey={revision}
          stringEnded={t('settings.timers.ended')}
        />
      )}
      {enabled && !running && (
        <Typography>{t('settings.timers.paused')}</Typography>
      )}
      {error && <Typography>⚠️</Typography>}
      {!isLoading && (
        <SetTimerDialog
          type={type}
          enabled={enabled}
          setTimer={onSetTimer}
          cancelTimer={onCancelTimer}
          waitSeconds={waitSeconds}
          setWaitSeconds={onSetWaitSeconds}
        />
      )}
    </Box>
  );
};

const Timer = ({ type }) => {
  const { t } = useTranslation();
  const timer = useTimer(type);

  return (
    <ListItem
      disableGutters
      sx={{ alignItems: 'center', gap: 2 }}
    >
      <ListItemText
        primary={t(`settings.timers.${type}.title`)}
        secondary={t(`settings.timers.${type}.label`)}
        sx={{ minWidth: 0 }}
      />
      <TimerActions
        {...timer}
        onSetTimer={timer.setTimer}
        onCancelTimer={timer.cancelTimer}
        onSetWaitSeconds={timer.setWaitSeconds}
        type={type}
      />
    </ListItem>
  );
};

export default Timer;

export {
  TimerActions,
  useTimer,
};
