import { useEffect, useState } from 'react';
import { without } from 'ramda';

import PubSubContext from './context';
import { initSockets } from '../../sockets';
import { SUBSCRIPTIONS } from '../../config';

const PubSubProvider = ({ children }) => {
  const [state, setState] = useState({});
  const [eventMeta, setEventMeta] = useState({});
  const [connectionVersion, setConnectionVersion] = useState(0);

  // Initialize sockets for player context
  useEffect(() => (
    initSockets({
      events: without(['playerstatus'], SUBSCRIPTIONS),
      setState,
      setMeta: setEventMeta,
      onReconnect: () => setConnectionVersion(version => version + 1),
    })
  ), []);

  const context = {
    connectionVersion,
    eventMeta,
    setState,
    state,
  };

  // Should be called <PlayerFunctions.Provider />
  // and `state` should be moved to PlayerStatus.Provider

  return(
      <PubSubContext.Provider value={context}>
        { children }
      </PubSubContext.Provider>
    )
};

export default PubSubProvider;
