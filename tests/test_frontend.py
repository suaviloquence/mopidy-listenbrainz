import logging
from datetime import datetime
from unittest import mock

import pytest
from mopidy.models import Album, Artist, Playlist, Ref, Track

from mopidy_listenbrainz import frontend as frontend_lib
from mopidy_listenbrainz.listenbrainz import PlaylistData

RECOMMENDATION_PREFIX = "listenbrainz:playlist:recommendation"
MBID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def frontend():
    config = {
        "listenbrainz": {
            "token": "xsjk",
            "url": "listenbrainz.example",
            "import_playlists": False,
            "search_schemes": ["local:"],
            "search_schemes_fallback": ["local:", "stream:"],
        },
        "proxy": {},
    }
    core = mock.Mock()
    frontend = frontend_lib.ListenbrainzFrontend(config, core)
    frontend.lb = mock.Mock()
    return frontend


def query(value):
    """Return a mock for a Mopidy ``Future`` whose ``get()`` returns value."""
    return mock.Mock(get=mock.Mock(return_value=value))


def make_track(**overrides):
    fields = {
        "uri": "local:track:1",
        "name": "Song Name",
        "artists": [Artist(name="Zed"), Artist(name="Amy"), Artist(name=None)],
        "album": Album(name="Album Name"),
        "length": 300_000,
        "musicbrainz_id": MBID,
    }
    fields.update(overrides)
    return Track(**fields)


# Scrobbling


def test_on_start_creates_listenbrainz_client(frontend):
    with (
        mock.patch.object(frontend_lib.musicbrainzngs, "set_useragent") as ua,
        mock.patch.object(frontend_lib, "Listenbrainz") as lb_class,
    ):
        frontend.on_start()

    ua.assert_called_once_with(
        frontend_lib.__dist_name__,
        frontend_lib.__version__,
        frontend_lib.__author_contact__,
    )
    lb_class.assert_called_once_with("xsjk", "listenbrainz.example", {})
    assert frontend.lb is lb_class.return_value


def test_on_start_imports_playlists_when_enabled(frontend):
    frontend.config["listenbrainz"]["import_playlists"] = True

    with (
        mock.patch.object(frontend_lib.musicbrainzngs, "set_useragent"),
        mock.patch.object(frontend_lib, "Listenbrainz"),
        mock.patch.object(frontend, "import_playlists") as import_playlists,
    ):
        frontend.on_start()

    import_playlists.assert_called_once_with()


def test_on_start_does_not_import_playlists_by_default(frontend):
    with (
        mock.patch.object(frontend_lib.musicbrainzngs, "set_useragent"),
        mock.patch.object(frontend_lib, "Listenbrainz"),
        mock.patch.object(frontend, "import_playlists") as import_playlists,
    ):
        frontend.on_start()

    import_playlists.assert_not_called()


def test_on_stop_cancels_playlist_timer(frontend):
    timer = mock.Mock()
    frontend.playlists_update_timer = timer

    frontend.on_stop()

    timer.cancel.assert_called_once_with()


def test_on_stop_without_timer_does_nothing(frontend):
    frontend.on_stop()


def test_track_playback_started_submits_now_playing(frontend):
    track = make_track()

    with mock.patch.object(frontend_lib.time, "time", return_value=1000):
        frontend.track_playback_started(mock.Mock(track=track))

    frontend.lb.submit_listen.assert_called_once_with(
        track="Song Name",
        artist="Amy, Zed",
        release="Album Name",
        musicbrainz_id=MBID,
        now_playing=True,
    )
    assert frontend.last_start_time == 1000


def test_track_playback_started_handles_missing_metadata(frontend):
    track = Track(uri="local:track:2", name=None)

    frontend.track_playback_started(mock.Mock(track=track))

    frontend.lb.submit_listen.assert_called_once_with(
        track="",
        artist="",
        release="",
        musicbrainz_id="",
        now_playing=True,
    )


@pytest.mark.parametrize(
    "length, time_position",
    [
        (None, 60_000),
        (29_000, 29_000),
        (300_000, 149_000),
        (700_000, 239_000),
    ],
)
def test_track_playback_ended_does_not_record_short_listens(
    frontend, length, time_position
):
    track = make_track(length=length)

    frontend.track_playback_ended(mock.Mock(track=track), time_position)

    frontend.lb.submit_listen.assert_not_called()


@pytest.mark.parametrize(
    "length, time_position",
    [
        (300_000, 150_000),
        (700_000, 240_000),
        (700_000, 700_000),
    ],
)
def test_track_playback_ended_records_scrobble(frontend, length, time_position):
    track = make_track(length=length)

    frontend.track_playback_ended(mock.Mock(track=track), time_position)

    frontend.lb.submit_listen.assert_called_once_with(
        track="Song Name",
        artist="Amy, Zed",
        release="Album Name",
        musicbrainz_id=MBID,
    )


def test_track_playback_ended_handles_missing_metadata(frontend):
    track = Track(
        uri="local:track:3",
        name=None,
        length=300_000,
        musicbrainz_id=None,
    )

    frontend.track_playback_ended(mock.Mock(track=track), 200_000)

    frontend.lb.submit_listen.assert_called_once_with(
        track="",
        artist="",
        release="",
        musicbrainz_id="",
    )


def test_track_playback_ended_uses_fallback_start_time(frontend):
    track = make_track(length=300_000)

    with mock.patch.object(frontend_lib.time, "time", return_value=5000):
        frontend.track_playback_ended(mock.Mock(track=track), 200_000)

    assert frontend.last_start_time == 5000 - 300


# Playlist generation and import


def test_collect_playlist_tracks_prefers_mbid_matches(frontend):
    track = make_track()
    frontend.library.search.return_value = query([mock.Mock(tracks=[track])])
    playlist_data = PlaylistData("pl-id", "Playlist", ["mbid-1"], 123)

    tracks = frontend._collect_playlist_tracks(playlist_data)

    assert tracks == (track,)
    frontend.library.search.assert_called_once_with(
        {"musicbrainz_trackid": ["mbid-1"]}, uris=["local:"]
    )


def test_collect_playlist_tracks_falls_back_to_musicbrainz_search(frontend):
    track = make_track()
    frontend.library.search.side_effect = [
        query([]),
        query([mock.Mock(tracks=[track])]),
    ]
    recording = {
        "recording": {
            "artist-credit-phrase": "Artist Name",
            "title": "Track Title",
        }
    }
    playlist_data = PlaylistData("pl-id", "Playlist", ["mbid-1"], 123)

    with mock.patch.object(
        frontend_lib.musicbrainzngs,
        "get_recording_by_id",
        return_value=recording,
    ) as get_recording:
        tracks = frontend._collect_playlist_tracks(playlist_data)

    assert tracks == (track,)
    get_recording.assert_called_once_with("mbid-1", includes=["artists"])
    assert frontend.library.search.call_args_list == [
        mock.call({"musicbrainz_trackid": ["mbid-1"]}, uris=["local:"]),
        mock.call(
            {"any": ["Artist Name", "Track Title"]}, uris=["local:", "stream:"]
        ),
    ]


def test_collect_playlist_tracks_skips_unknown_tracks(frontend):
    frontend.library.search.return_value = query([])
    playlist_data = PlaylistData("pl-id", "Playlist", ["mbid-1", "mbid-2"], 123)

    with mock.patch.object(
        frontend_lib.musicbrainzngs,
        "get_recording_by_id",
        return_value={"recording": {}},
    ):
        tracks = frontend._collect_playlist_tracks(playlist_data)

    assert tracks == ()


def test_collect_playlist_tracks_keeps_found_tracks_when_others_skipped(
    frontend,
):
    track = make_track()
    frontend.library.search.side_effect = [
        query([mock.Mock(tracks=[track])]),
        query([]),
    ]
    playlist_data = PlaylistData("pl-id", "Playlist", ["mbid-1", "mbid-2"], 123)

    with mock.patch.object(
        frontend_lib.musicbrainzngs,
        "get_recording_by_id",
        return_value=None,
    ):
        tracks = frontend._collect_playlist_tracks(playlist_data)

    assert tracks == (track,)


def test_import_playlists_creates_and_saves_new_playlist(frontend):
    track = make_track()
    playlist_data = PlaylistData("pl-1", "Recommendations", ["mbid-1"], 1234)
    frontend.lb.list_playlists_created_for_user.return_value = [playlist_data]
    frontend.playlists.as_list.return_value = query([])
    uri = f"{RECOMMENDATION_PREFIX}:pl-1"
    frontend.playlists.create.return_value = query(Playlist(uri=uri, name=uri))
    frontend.playlists.save.side_effect = lambda playlist: query(playlist)
    frontend.library.search.return_value = query([mock.Mock(tracks=[track])])

    with (
        mock.patch.object(frontend_lib, "Timer") as timer_class,
        mock.patch.object(frontend_lib, "datetime") as datetime_class,
    ):
        datetime_class.now.return_value = datetime(2026, 1, 5, 12, 0)  # Monday
        frontend.import_playlists()

    frontend.playlists.create.assert_called_once_with(
        name=uri, uri_scheme="listenbrainz"
    )
    saved = frontend.playlists.save.call_args.args[0]
    assert saved.uri == uri
    assert saved.name == "Recommendations"
    assert saved.tracks == (track,)
    assert saved.last_modified == 1234
    frontend.playlists.delete.assert_not_called()
    timer_class.assert_called_once_with(
        7 * 24 * 60 * 60, frontend.import_playlists
    )
    timer_class.return_value.start.assert_called_once_with()


def test_import_playlists_updates_existing_playlist(frontend, caplog):
    caplog.set_level(logging.INFO, logger="mopidy_listenbrainz.frontend")
    track = make_track()
    playlist_data = PlaylistData("pl-1", "Recommendations", ["mbid-1"], 1234)
    uri = f"{RECOMMENDATION_PREFIX}:pl-1"
    existing = Ref.playlist(uri=uri, name=uri)
    frontend.lb.list_playlists_created_for_user.return_value = [playlist_data]
    frontend.playlists.as_list.return_value = query([existing])
    frontend.playlists.save.side_effect = lambda playlist: query(playlist)
    frontend.library.search.return_value = query([mock.Mock(tracks=[track])])

    with (
        mock.patch.object(frontend_lib, "Timer"),
        mock.patch.object(frontend_lib, "datetime") as datetime_class,
    ):
        datetime_class.now.return_value = datetime(2026, 1, 5, 12, 0)
        frontend.import_playlists()

    frontend.playlists.create.assert_not_called()
    saved = frontend.playlists.save.call_args.args[0]
    assert saved.uri == uri
    assert saved.tracks == (track,)
    frontend.playlists.delete.assert_not_called()
    assert "Successfully imported ListenBrainz playlists: 1" in caplog.text


def test_import_playlists_skips_empty_and_deletes_obsolete_playlists(frontend):
    obsolete_uri = f"{RECOMMENDATION_PREFIX}:old"
    local_uri = "local:playlist:1"
    obsolete = Ref.playlist(uri=obsolete_uri, name=obsolete_uri)
    local = Ref.playlist(uri=local_uri, name="Local")
    frontend.lb.list_playlists_created_for_user.return_value = [
        PlaylistData("empty", "Empty", [], 1234)
    ]
    frontend.playlists.as_list.return_value = query([obsolete, local])

    with (
        mock.patch.object(frontend_lib, "Timer"),
        mock.patch.object(frontend_lib, "datetime") as datetime_class,
    ):
        datetime_class.now.return_value = datetime(2026, 1, 5, 12, 0)
        frontend.import_playlists()

    frontend.library.search.assert_not_called()
    frontend.playlists.create.assert_not_called()
    frontend.playlists.save.assert_not_called()
    frontend.playlists.delete.assert_called_once_with(obsolete_uri)


def test_import_playlists_does_not_save_when_creation_fails(frontend):
    playlist_data = PlaylistData("pl-1", "Recommendations", ["mbid-1"], 1234)
    frontend.lb.list_playlists_created_for_user.return_value = [playlist_data]
    frontend.playlists.as_list.return_value = query([])
    frontend.playlists.create.return_value = query(None)
    frontend.library.search.return_value = query(
        [mock.Mock(tracks=[make_track()])]
    )

    with (
        mock.patch.object(frontend_lib, "Timer"),
        mock.patch.object(frontend_lib, "datetime") as datetime_class,
    ):
        datetime_class.now.return_value = datetime(2026, 1, 5, 12, 0)
        frontend.import_playlists()

    frontend.playlists.save.assert_not_called()
    frontend.playlists.delete.assert_not_called()


def test_import_playlists_ignores_failed_save(frontend, caplog):
    caplog.set_level(logging.INFO, logger="mopidy_listenbrainz.frontend")
    playlist_data = PlaylistData("pl-1", "Recommendations", ["mbid-1"], 1234)
    uri = f"{RECOMMENDATION_PREFIX}:pl-1"
    frontend.lb.list_playlists_created_for_user.return_value = [playlist_data]
    frontend.playlists.as_list.return_value = query([])
    frontend.playlists.create.return_value = query(Playlist(uri=uri, name=uri))
    frontend.playlists.save.return_value = query(None)
    frontend.library.search.return_value = query(
        [mock.Mock(tracks=[make_track()])]
    )

    with (
        mock.patch.object(frontend_lib, "Timer"),
        mock.patch.object(frontend_lib, "datetime") as datetime_class,
    ):
        datetime_class.now.return_value = datetime(2026, 1, 5, 12, 0)
        frontend.import_playlists()

    frontend.playlists.save.assert_called_once()
    assert "Successfully imported ListenBrainz playlists: 0" in caplog.text
