import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { CircularProgress, Grid, List, Typography } from '@mui/material';

import SongListItem from '../../../../Library/lists/albums/song-list/song-list-item'
import NoMusicSelected from './no-music-selected';

import request from '../../../../../utils/request';

const SelectecSingle = ({ values: [song_url, provider] }) => {
  const { t } = useTranslation();
  const [song, setSong] = useState(null);
  const [error, setError] = useState(null);
  const [isLoading, setIsLoading] = useState(Boolean(song_url));

  useEffect(() => {
    let isCurrent = true;
    if (!song_url) {
      setSong(null);
      setError(null);
      setIsLoading(false);
      return () => {
        isCurrent = false;
      };
    }
    const getSongList = async () => {
      setIsLoading(true);
      setError(null);
      const { result, error } = await request('getSongByUrl', { song_url, provider });
      if (!isCurrent) return;
      setIsLoading(false);

      if (error) {
        setSong(null);
        setError(error);
      }
      else if (Array.isArray(result) && result.length > 0 && result[0]) {
        setSong(result[0]);
      }
      else {
        setSong(null);
        setError(new Error('Song not found'));
      }
    }

    getSongList();
    return () => {
      isCurrent = false;
    };
  }, [provider, song_url]);

  if (error) {
    return (
      <Typography>
        {t('cards.controls.actions.play-music.loading-song-error')}
      </Typography>
    );
  }

  if (isLoading) {
    return (
      <Grid
        container
        sx={{
            display: 'flex',
            justifyContent: 'center',
            marginTop: '20px',
            marginBottom: '20px',
          }}>
        <CircularProgress size={20} />
      </Grid>
    );
  }

  if (song_url && song) {
    return (
      <List sx={{ width: '100%' }}>
        <SongListItem song={song} />
      </List>
    );
  }

  return <NoMusicSelected />
};

export default SelectecSingle;
