import logging
import time
from datetime import datetime, timedelta
from threading import Event, Timer
from typing import List, Tuple

import musicbrainzngs
import pykka
from mopidy.core import CoreListener
from mopidy.models import Playlist, Track
from mopidy.types import Uri

from . import __dist_name__, __version__, __author_contact__
from .listenbrainz import Listenbrainz, PlaylistData

logger = logging.getLogger(__name__)


class PlaylistImportCancelled(Exception):
    pass


class ListenbrainzFrontend(pykka.ThreadingActor, CoreListener):
    lb: Listenbrainz

    def __init__(self, config, core):
        super().__init__()
        self.config = config
        self.library = core.library
        self.playlists = core.playlists
        self.last_start_time = None
        self.playlists_import_timer: Timer | None = None
        self.interrupt_playlists_import = Event()

    def on_start(self):
        musicbrainzngs.set_useragent(
            __dist_name__, __version__, __author_contact__
        )

        if self.config["listenbrainz"].get("import_playlists", False):
            validated_token_callback = self.schedule_playlists_import
            search_schemes = self.config["listenbrainz"].get(
                "search_schemes", ["local:"]
            )
            if len(search_schemes) > 0:
                logger.debug(
                    f"Will limit track searches to URIs: {search_schemes}"
                )
            else:
                msg = (
                    "Track searches among all backends aren't stable! "
                    "Better configure `search_schemes' to match your "
                    "favorite backend"
                )
                logger.warning(msg)
        else:
            validated_token_callback = None

        self.lb = Listenbrainz(
            self.config["listenbrainz"]["token"],
            self.config["listenbrainz"]["url"],
            self.config["proxy"],
            validated_token_callback=validated_token_callback,
        )
        self.lb.schedule_token_validation()

    def on_stop(self):
        self.stop_playlists_import()
        self.lb.cancel_token_validation()
        self.lb = None

    def schedule_playlists_import(self) -> None:
        """Schedule a import of playlists.

        The ``import_playlists()`` method is called in a dedicated
        thread inherited from a timer, stored in
        ``playlists_import_timer``.

        There's a one week delay or no delay, depending on whether
        ``playlists_import_timer`` is not None when the function is
        called.

        This method is thread-safe. It is called from the thread
        performing the import to obtain a periodic import."""
        if self.playlists_import_timer is None:
            timer_interval = 0
        else:
            now = datetime.now()
            days_until_next_monday = 7 - now.weekday()
            timer_interval = timedelta(
                days=days_until_next_monday
            ).total_seconds()

        logger.debug(f"Playlist update scheduled in {timer_interval} seconds")
        self.playlists_import_timer = Timer(
            timer_interval, self.import_playlists
        )
        self.playlists_import_timer.start()

    def stop_playlists_import(self) -> None:
        if self.playlists_import_timer is not None:
            logger.debug("Stopping playlists import")
            self.interrupt_playlists_import.set()
            self.playlists_import_timer.cancel()
            self.playlists_import_timer.join(timeout=5.0)
            self.playlists_import_timer = None

    def import_playlists(self) -> None:
        # method meant to be called in a dedicated thread (eg a timer)
        # to allow the pikka actor to process events
        try:
            self._import_playlists()
        except PlaylistImportCancelled:
            logger.info("Playlist import cancelled")
        except Exception as e:
            logger.error(f"Unexpected error in playlist import, {e!r}")
        else:
            self.schedule_playlists_import()

    def _import_playlists(self) -> None:
        logger.info("Importing ListenBrainz playlists")

        import_count = 0
        playlist_datas = self.lb.list_playlists_created_for_user()
        logger.debug(f"Found {len(playlist_datas)} playlists to import")

        existing_playlists = self.playlists.as_list().get()
        recommendation_playlist_uri_prefix = (
            "listenbrainz:playlist:recommendation"
        )
        filtered_existing_playlists = dict(
            [
                (ref.uri, ref)
                for ref in existing_playlists
                if ref.uri.startswith(recommendation_playlist_uri_prefix)
            ]
        )

        for playlist_data in playlist_datas:
            if self.interrupt_playlists_import.is_set():
                raise PlaylistImportCancelled()

            source = playlist_data.playlist_id
            playlist_uri = Uri(
                f"{recommendation_playlist_uri_prefix}:{playlist_data.playlist_id}"
            )
            tracks = self._collect_playlist_tracks(playlist_data)

            if len(tracks) == 0:
                logger.debug(
                    f"Skipping import of playlist with no known track for {source!r}"
                )
                continue

            if playlist_uri in filtered_existing_playlists:
                filtered_existing_playlists.pop(playlist_uri)
                # must pop since filtered_existing_playlists will
                # finally be deleted

                logger.debug(f"Already known playlist {str(playlist_uri)}")
                # maybe there're new tracks in Mopidy's database...
            else:
                query = self.playlists.create(
                    name=playlist_uri, uri_scheme="listenbrainz"
                )
                # Hack, hack: The backend uses first parameter as URI,
                # not name...
                playlist = query.get()
                if playlist is None:
                    logger.warning(f"Failed to create playlist for {source!r}")
                    continue

                logger.debug(f"Playlist {playlist.uri!r} created")

            complete_playlist = Playlist(
                uri=playlist_uri,
                name=playlist_data.name,
                tracks=tracks,
                last_modified=playlist_data.last_modified,
            )
            query = self.playlists.save(complete_playlist)
            playlist = query.get()
            if playlist is None:
                logger.warning(f"Failed to save playlist for {source!r}")
            else:
                import_count += 1
                logger.debug(
                    f"Playlist saved with {len(playlist.tracks)} tracks {playlist.uri!r}"
                )

        for playlist in filtered_existing_playlists.values():
            if self.interrupt_playlists_import.is_set():
                raise PlaylistImportCancelled()
            logger.debug(f"Deletion of obsolete playlist {playlist.uri!r}")
            self.playlists.delete(playlist.uri)

        logger.info(
            f"Successfully imported ListenBrainz playlists: {import_count}"
        )

    def _collect_playlist_tracks(
        self, playlist_data: PlaylistData
    ) -> Tuple[Track, ...]:
        tracks: List[Track] = []
        search_schemes_mbid = self.config["listenbrainz"].get(
            "search_schemes", ["local:"]
        )
        search_schemes_fallback = self.config["listenbrainz"].get(
            "search_schemes_fallback", ["local:"]
        )

        for track_mbid in playlist_data.track_mbids:
            if self.interrupt_playlists_import.is_set():
                raise PlaylistImportCancelled()

            # try in the library first by MB id
            query = self.library.search(
                {"musicbrainz_trackid": [track_mbid]}, uris=search_schemes_mbid
            )
            results = query.get()

            found_tracks = [t for r in results for t in r.tracks]
            if len(found_tracks) == 0:
                # retrieve track information from MB
                try:
                    mb_recording_query = musicbrainzngs.get_recording_by_id(
                        track_mbid, includes=["artists"]
                    )
                except musicbrainzngs.musicbrainz.MusicBrainzError as e:
                    logger.warning(f"Failed to request MusicBrainz, {e!r}")
                    continue

                if mb_recording_query and mb_recording_query["recording"]:
                    mb_recording = mb_recording_query["recording"]

                    # try again with album artist name and track title
                    artist_name = mb_recording["artist-credit-phrase"]
                    track_name = mb_recording["title"]
                    query = self.library.search(
                        {
                            # very few backends support artist+track name queries,
                            # so we use a keyword search, although it will be less precise
                            "any": [artist_name, track_name]
                        },
                        uris=search_schemes_fallback,
                    )
                    results = query.get()

            found_tracks = [t for r in results for t in r.tracks]
            if len(found_tracks) == 0:
                continue

            tracks.append(found_tracks[0])
        return tuple(tracks)

    def track_playback_started(self, tl_track):
        track = tl_track.track
        artists = ", ".join(
            sorted([a.name for a in track.artists if a.name is not None])
        )
        self.last_start_time = int(time.time())
        logger.debug(f"Now playing track: {artists} - {track.name}")

        album_name = (
            track.album.name if track.album and track.album.name else ""
        )
        mbid = str(track.musicbrainz_id) if track.musicbrainz_id else ""
        self.lb.submit_listen(
            track=track.name or "",
            artist=artists,
            release=album_name,
            musicbrainz_id=mbid,
            now_playing=True,
        )

    def track_playback_ended(self, tl_track, time_position):
        track = tl_track.track
        artists = ", ".join(
            sorted([a.name for a in track.artists if a.name is not None])
        )
        duration = track.length and track.length // 1000 or 0
        time_position = time_position // 1000
        if duration < 30:
            logger.debug(f"Track too short to record. ({duration} < 30s)")
            return
        if time_position < duration // 2 and time_position < 240:
            logger.debug(
                "Track not played long enough to record. (50%% or 240s)"
            )
            return
        if self.last_start_time is None:
            self.last_start_time = int(time.time()) - duration
        logger.debug(f"Recording listen of track: {artists} - {track.name}")

        album_name = (
            track.album.name if track.album and track.album.name else ""
        )
        mbid = str(track.musicbrainz_id) if track.musicbrainz_id else ""
        self.lb.submit_listen(
            track=track.name or "",
            artist=artists,
            release=album_name,
            musicbrainz_id=mbid,
        )
