from datetime import datetime
from unittest import mock

import pytest

from mopidy_listenbrainz import __version__
from mopidy_listenbrainz import listenbrainz as listenbrainz_lib
from mopidy_listenbrainz.listenbrainz import (
    Listenbrainz,
    PlaylistData,
    playlist_identifier_to_id,
    track_identifier_to_mbid,
)

MBID = "11111111-1111-1111-1111-111111111111"


def make_listenbrainz(user_name="user"):
    listenbrainz = Listenbrainz.__new__(Listenbrainz)
    listenbrainz.token = "token"
    listenbrainz.url = "listenbrainz.example"
    listenbrainz.user_name = user_name
    listenbrainz.client = mock.Mock()
    return listenbrainz


def response(payload, status_code=200):
    return mock.Mock(
        status_code=status_code,
        json=mock.Mock(return_value=payload),
    )


@pytest.mark.parametrize(
    "identifier, expected",
    [
        ("https://listenbrainz.org/playlist/abc-123", "abc-123"),
        ("http://listenbrainz.org/playlist/abc", "abc"),
        ("https://listenbrainz.org/user/someone", None),
        ("https://listenbrainz.org/", None),
    ],
)
def test_playlist_identifier_to_id(identifier, expected):
    assert playlist_identifier_to_id(identifier) == expected


@pytest.mark.parametrize(
    "identifier, expected",
    [
        ("https://musicbrainz.org/recording/abc-123", "abc-123"),
        ("http://musicbrainz.org/recording/abc", "abc"),
        ("https://musicbrainz.org/release/abc", None),
        ("https://musicbrainz.org/", None),
    ],
)
def test_track_identifier_to_mbid(identifier, expected):
    assert track_identifier_to_mbid(identifier) == expected


# Playlist data generation


def test_collect_playlist_data_builds_playlist_data():
    listenbrainz = make_listenbrainz()
    date = "2024-05-16T17:25:51+00:00"
    listenbrainz.client.get.return_value = response(
        {
            "playlist": {
                "title": "Recommendations",
                "date": date,
                "track": [
                    {
                        "identifier": [
                            "https://musicbrainz.org/recording/rec-1",
                            "https://example.org/other-identifier",
                        ]
                    },
                    {"identifier": ("https://musicbrainz.org/recording/rec-2")},
                    {"identifier": ["https://example.org/not-a-recording"]},
                    {"identifier": []},
                ],
            }
        }
    )

    playlist_data = listenbrainz._collect_playlist_data(
        "https://listenbrainz.org/playlist/pl-id"
    )

    expected_date = int(datetime.fromisoformat(date).timestamp())
    assert playlist_data == PlaylistData(
        "pl-id", "Recommendations", ["rec-1", "rec-2"], expected_date
    )
    listenbrainz.client.get.assert_called_once_with(
        url="https://listenbrainz.example/1/playlist/pl-id",
        headers={"Authorization": "Token token"},
    )


@pytest.mark.parametrize(
    "payload",
    [
        {
            "playlist": {
                "date": "2024-05-16T17:25:51+00:00",
                "track": [
                    {"identifier": "https://musicbrainz.org/recording/rec-1"}
                ],
            }
        },
        {
            "playlist": {
                "title": "Recommendations",
                "date": "not-a-date",
                "track": [
                    {"identifier": "https://musicbrainz.org/recording/rec-1"}
                ],
            }
        },
        {
            "playlist": {
                "title": "Recommendations",
                "date": None,
                "track": [
                    {"identifier": "https://musicbrainz.org/recording/rec-1"}
                ],
            }
        },
        {
            "playlist": {
                "title": "Recommendations",
                "date": "2024-05-16T17:25:51+00:00",
                "track": [],
            }
        },
        {
            "playlist": {
                "title": "Recommendations",
                "date": "2024-05-16T17:25:51+00:00",
                "track": [
                    {"identifier": "https://example.org/not-a-recording"}
                ],
            }
        },
    ],
)
def test_collect_playlist_data_rejects_incomplete_playlist(payload):
    listenbrainz = make_listenbrainz()
    listenbrainz.client.get.return_value = response(payload)

    assert (
        listenbrainz._collect_playlist_data(
            "https://listenbrainz.org/playlist/pl-id"
        )
        is None
    )


def test_collect_playlist_data_returns_none_on_http_error():
    listenbrainz = make_listenbrainz()
    listenbrainz.client.get.return_value = response({}, status_code=500)

    assert (
        listenbrainz._collect_playlist_data(
            "https://listenbrainz.org/playlist/pl-id"
        )
        is None
    )


def test_collect_playlist_data_rejects_invalid_identifier():
    listenbrainz = make_listenbrainz()

    assert (
        listenbrainz._collect_playlist_data(
            "https://listenbrainz.org/user/someone"
        )
        is None
    )
    listenbrainz.client.get.assert_not_called()


def test_list_playlists_created_for_user_requires_user_name():
    listenbrainz = make_listenbrainz(user_name=None)

    assert listenbrainz.list_playlists_created_for_user() == []
    listenbrainz.client.get.assert_not_called()


def test_list_playlists_created_for_user_skips_missing_identifier():
    listenbrainz = make_listenbrainz()
    listenbrainz.client.get.return_value = response(
        {"playlists": [{"playlist": {}}, {"playlist": {}}]}
    )

    assert listenbrainz.list_playlists_created_for_user() == []
    listenbrainz.client.get.assert_called_once_with(
        url=(
            "https://listenbrainz.example" "/1/user/user/playlists/createdfor"
        ),
        headers={"Authorization": "Token token"},
    )


def test_list_playlists_created_for_user_collects_unique_playlists():
    listenbrainz = make_listenbrainz()
    listenbrainz.client.get.side_effect = [
        response(
            {
                "playlists": [
                    {
                        "playlist": {
                            "identifier": "https://listenbrainz.org/playlist/one"
                        }
                    },
                    {
                        "playlist": {
                            "identifier": "https://listenbrainz.org/playlist/one"
                        }
                    },
                    {"playlist": {}},
                    {
                        "playlist": {
                            "identifier": "https://listenbrainz.org/playlist/bad"
                        }
                    },
                    {
                        "playlist": {
                            "identifier": "https://listenbrainz.org/playlist/two"
                        }
                    },
                ]
            }
        ),
        response(
            {
                "playlist": {
                    "title": "Playlist One",
                    "date": "2024-01-01T00:00:00+00:00",
                    "track": [
                        {
                            "identifier": (
                                "https://musicbrainz.org/recording/rec-1"
                            )
                        }
                    ],
                }
            }
        ),
        response({"playlist": {"title": "Broken playlist"}}),
        response(
            {
                "playlist": {
                    "title": "Playlist Two",
                    "date": "2024-01-02T00:00:00+00:00",
                    "track": [
                        {
                            "identifier": (
                                "https://musicbrainz.org/recording/rec-2"
                            )
                        }
                    ],
                }
            }
        ),
    ]

    playlists = listenbrainz.list_playlists_created_for_user()

    assert [(p.playlist_id, p.name) for p in playlists] == [
        ("one", "Playlist One"),
        ("two", "Playlist Two"),
    ]
    assert listenbrainz.client.get.call_count == 4


# Listen submission


def test_submit_listen_sends_now_playing():
    listenbrainz = make_listenbrainz()
    listenbrainz.client.post.return_value = response({})

    listenbrainz.submit_listen(
        track="Song Name",
        artist="Artist Name",
        release="Album Name",
        musicbrainz_id=MBID,
        now_playing=True,
    )

    listenbrainz.client.post.assert_called_once_with(
        url="https://listenbrainz.example/1/submit-listens",
        json={
            "listen_type": "playing_now",
            "payload": [
                {
                    "track_metadata": {
                        "track_name": "Song Name",
                        "artist_name": "Artist Name",
                        "release_name": "Album Name",
                        "additional_info": {
                            "media_player": "Mopidy",
                            "submission_client": "Mopidy-Listenbrainz",
                            "submission_client_version": __version__,
                            "track_mbid": MBID,
                        },
                    }
                }
            ],
        },
        headers={"Authorization": "Token token"},
    )


def test_submit_listen_sends_scrobble_with_timestamp():
    listenbrainz = make_listenbrainz()
    listenbrainz.client.post.return_value = response({})

    with mock.patch.object(
        listenbrainz_lib.time, "time", return_value=1234567890
    ):
        listenbrainz.submit_listen(track="Song Name", artist="Artist Name")

    listenbrainz.client.post.assert_called_once_with(
        url="https://listenbrainz.example/1/submit-listens",
        json={
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1234567890,
                    "track_metadata": {
                        "track_name": "Song Name",
                        "artist_name": "Artist Name",
                        "release_name": "",
                        "additional_info": {
                            "media_player": "Mopidy",
                            "submission_client": "Mopidy-Listenbrainz",
                            "submission_client_version": __version__,
                        },
                    },
                }
            ],
        },
        headers={"Authorization": "Token token"},
    )


@pytest.mark.parametrize(
    "track, artist",
    [("", "Artist Name"), ("Song Name", ""), ("", "")],
)
def test_submit_listen_skips_incomplete_track(track, artist):
    listenbrainz = make_listenbrainz()

    listenbrainz.submit_listen(track=track, artist=artist)

    listenbrainz.client.post.assert_not_called()


@pytest.mark.parametrize("status_code", [400, 401, 429, 500])
def test_submit_listen_ignores_http_errors(status_code):
    listenbrainz = make_listenbrainz()
    listenbrainz.client.post.return_value = response(
        {}, status_code=status_code
    )

    listenbrainz.submit_listen(track="Song Name", artist="Artist Name")

    listenbrainz.client.post.assert_called_once()
