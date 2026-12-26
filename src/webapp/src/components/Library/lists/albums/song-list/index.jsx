import { memo, useEffect, useState } from 'react';
import { useParams, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import {
  Alert,
  CircularProgress,
  Grid,
  List,
  Typography,
} from '@mui/material';

import request from '../../../../../utils/request';

import SongListHeader from './song-list-header';
import SongListHeadline from './song-list-headline';
import SongListControls from './song-list-controls';
import SongListItem from './song-list-item';

const SongList = ({
  isSelecting,
  provider: providerProperty,
  registerMusicToCard,
  view: viewProperty,
}) => {
  const { t } = useTranslation();
  const { artist, album, provider: routeProvider, view: routeView } = useParams();
  const [searchParams] = useSearchParams();
  const provider = providerProperty || routeProvider || 'mpd';
  const view = viewProperty || routeView || 'albums';
  const contentUri = searchParams.get('content_uri') || undefined;
  const [songs, setSongs] = useState([]);
  const [error, setError] = useState(null);
  const [playError, setPlayError] = useState(null);
  const [isLoading, setIsLoading] = useState(true);

  useEffect(() => {
    let isCurrent = true;
    const getSongList = async () => {
      setIsLoading(true);
      setError(null);
      setPlayError(null);
      try {
        const { result, error } = await request(
          'songList',
          {
            album,
            albumartist: artist,
            content_uri: contentUri,
            provider,
          }
        );
        if (!isCurrent) return;
        if (result) {
          setSongs(result);
        }
        if (error) setError(error);
      }
      catch (unexpectedError) {
        if (isCurrent) setError(unexpectedError);
      }
      finally {
        if (isCurrent) setIsLoading(false);
      }
    }

    getSongList();
    return () => {
      isCurrent = false;
    };
  }, [album, artist, contentUri, provider]);

  return (
    <Grid container id="song-list" size={12}>
      <SongListHeader provider={provider} view={view} />
      <SongListHeadline
        album={album}
        artist={artist}
      />
      <SongListControls
        album={album}
        albumartist={artist}
        contentUri={contentUri}
        disabled={songs.length === 0}
        isSelecting={isSelecting}
        provider={provider}
        registerMusicToCard={registerMusicToCard}
      />
      {playError &&
        <Grid size={12} sx={{ padding: '0 8px', marginTop: 1 }}>
          <Alert onClose={() => setPlayError(null)} severity="error">
            {playError}
          </Alert>
        </Grid>
      }
      <Grid
        container
        size={12}
        spacing={1}
        sx={{
          display: 'flex',
          justifyContent: 'center',
          marginTop: '0'
        }}
      >
        {isLoading
          ? <CircularProgress />
          : <List sx={{ width: '100%' }}>
              {songs.map(song =>
                <SongListItem
                  key={song.file || song.track}
                  song={song}
                  isSelecting={isSelecting}
                  onPlayError={(err) => setPlayError(
                    typeof err === 'string'
                      ? err
                      : (err?.message || t('library.playback-error', { defaultValue: 'Could not start playback.' })),
                  )}
                  registerMusicToCard={registerMusicToCard}
                />
              )}
            </List>
        }
        {error &&
          <Typography>{`${t('library.albums.no-songs-in-album')} 🤔`}</Typography>
        }
      </Grid>
    </Grid>
  );
}

export default memo(SongList);
