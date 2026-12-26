import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  CircularProgress,
  Grid,
  FormControl,
  FormControlLabel,
  Radio,
  RadioGroup,
  Typography,
} from '@mui/material';

import request from '../../../utils/request';

const Outputs = () => {
  const { t } = useTranslation();

  const [activeSink, setActiveSink] = useState(null);
  const [sinkList, setSinkList] = useState([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isError, setIsError] = useState(false);

  const setOutput = (event, sink_index) => {
    setActiveSink(sink_index);

    setIsLoading(true);
    (async () => {
      await request('setAudioOutput', { sink_index: parseInt(sink_index) });
    })();
    setIsLoading(false);
  }

  useEffect(() => {
    let isCurrent = true;
    const fetchAudioOutputs = async () =>  {
      const { result, error } = await request('getAudioOutputs');
      if (!isCurrent) return;
      setIsLoading(false);

      if (error || !result) {
        setIsError(true);
        return console.error(error);
      }

      const { active_sink, sink_list = [] } = result;
      const activeSinkIndex = sink_list.findIndex(
        ({ pulse_sink_name }) => pulse_sink_name === active_sink,
      );

      setActiveSink(activeSinkIndex >= 0 ? activeSinkIndex : null);
      setSinkList(sink_list);
    }

    fetchAudioOutputs();
    return () => {
      isCurrent = false;
    };
  }, []);

  return (
    <Grid container sx={{ flexDirection: 'column' }}>
      <Grid
        container
        sx={{
          alignItems: 'center',
          justifyContent: 'space-between',
        }}
      >
        <Typography>{t('settings.audio.outputs.title')}</Typography>
        {isLoading && <CircularProgress size={20} />}
        {isError && <Typography>⚠️</Typography>}
      </Grid>
      <FormControl component="fieldset">
          <RadioGroup
            aria-label={t('settings.audio.outputs.title')}
            name="audio-outputs"
            value={activeSink ?? ''}
            onChange={setOutput}
          >
            {sinkList.map(({ alias }, index) =>
              <FormControlLabel
                control={<Radio />}
                label={alias}
                key={index}
                value={index}
              />
            )}
          </RadioGroup>
        </FormControl>
    </Grid>
  );
};

export default Outputs;
