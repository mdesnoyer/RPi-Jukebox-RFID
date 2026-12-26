import { useContext, useEffect, useRef, useState } from 'react';
import { omit } from 'ramda';
import { useTranslation } from 'react-i18next';

import PubSubContext from '../../context/pubsub/context';
import CardsForm from './form';
import { useLocation } from 'react-router-dom';

const CardsRegister = () => {
  const { t } = useTranslation();
  const {
    state: { 'rfid.card_id': swipedCardId },
    setState
  } = useContext(PubSubContext);
  const { state: locationState } = useLocation();
  const { registerCard } = locationState || {};
  const initialSwipedCardId = useRef(swipedCardId);

  const [cardId, setCardId] = useState(registerCard?.cardId);
  const [actionData, setActionData] = useState(registerCard?.actionData || {});

  useEffect(() => {
    setState(state => (omit(['rfid.card_id'], state)));
  }, [setState]);

  useEffect(() => {
    if (registerCard?.cardId) {
      setCardId(registerCard.cardId);
      return;
    }
    if (!swipedCardId) {
      initialSwipedCardId.current = undefined;
      return;
    }
    if (swipedCardId !== initialSwipedCardId.current) {
      setCardId(swipedCardId);
    }
  }, [registerCard?.cardId, swipedCardId]);

  return (
    <CardsForm
      title={t('cards.register.register-card')}
      cardId={cardId}
      actionData={actionData}
      setActionData={setActionData}
    />
  );
};

export default CardsRegister;
