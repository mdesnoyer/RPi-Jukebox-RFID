import { useEffect } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Grid,
  FormControl,
  FormControlLabel,
  Radio,
  RadioGroup,
  Typography,
} from '@mui/material';

import {
  getActionAndCommand,
  getArgsValues,
} from '../utils.js';

const OptionsSelector = ({
  actionType,
  actionData,
  handleActionDataChange,
  optionLabel,
  options,
}) => {
  const { t } = useTranslation();
  const { action, command } = getActionAndCommand(actionData);
  const [option] = getArgsValues(actionData);
  const defaultOption = options[0]?.value;

  useEffect(() => {
    if (option === undefined && defaultOption !== undefined) {
      handleActionDataChange(action, command, { option: defaultOption });
    }
  }, [action, command, defaultOption, handleActionDataChange, option]);

  const onChange = (event, option) => {
    handleActionDataChange(action, command, { option })
  };

  return (
    <Grid
      container
      sx={{
        alignItems: 'center',
        marginTop: '20px',
      }}
    >
      <Grid size={12}>
        <Typography>
          {t(optionLabel)}
        </Typography>
        <FormControl component="fieldset">
          <RadioGroup
            aria-label={actionType}
            name={`${actionType}_options`}
            value={option ?? defaultOption ?? ''}
            onChange={onChange}
          >
            {options.map(({ labelKey, value }) => (
              <FormControlLabel
                key={value}
                control={<Radio />}
                label={t(labelKey)}
                value={value}
              />
            ))}
          </RadioGroup>
        </FormControl>
      </Grid>
    </Grid>
  );
};

export default OptionsSelector;
