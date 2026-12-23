import datetime
import json
import logging
import threading
import time
from dataclasses import dataclass
from importlib.metadata import distribution
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import urlparse


from mopidy import httpclient

import httpx
from httpcore import ConnectError

from . import __version__

logger = logging.getLogger(__name__)

# Listenbrainz API
LIST_PLAYLIST_CREATED_FOR_ENDPOINT = "/1/user/{user}/playlists/createdfor"
PLAYLIST_ENDPOINT = "/1/playlist/{playlist_id}"
SUBMIT_LISTEN_ENDPOINT = "/1/submit-listens"
VALIDATE_TOKEN_ENDPOINT = "/1/validate-token"

MAX_TOKEN_VALIDATION_ATTEMPTS = 5


@dataclass
class PlaylistData:
    playlist_id: str
    name: str
    track_mbids: List[str]
    last_modified: int


def playlist_identifier_to_id(playlist_identifier: str) -> Optional[str]:
    playlist_path = urlparse(playlist_identifier).path
    path_prefix = "/playlist/"
    return (
        playlist_path[len(path_prefix) :]
        if playlist_path.startswith(path_prefix)
        else None
    )


def track_identifier_to_mbid(track_identifier: str) -> Optional[str]:
    track_path = urlparse(track_identifier).path
    path_prefix = "/recording/"
    return (
        track_path[len(path_prefix) :]
        if track_path.startswith(path_prefix)
        else None
    )


def get_http_client(proxy_config, user_agent):
    full_user_agent = httpclient.format_user_agent(user_agent)
    client = httpx.Client(
        proxy=httpclient.format_proxy(proxy_config),
        headers={
            "User-Agent": full_user_agent,
            "Accept": "application/json",
        },
    )
    return ListenBrainzThrottle(client)


class _RequestError(Exception):
    pass


def check_response_status(response: httpx.Response) -> None:
    if response.status_code == 200:
        return
    elif response.status_code == 400:
        logger.warning("Bad request")
    elif response.status_code == 401:
        logger.warning("Unauthorized request")
    else:
        logger.warning(f"Unhandled status code {response.status_code}")

    raise _RequestError


class ListenBrainzThrottle:
    """Introduce delay between requests to ListenBrainz to avoid rate-limit.

    A minimal delay of 1s is applied between requests.

    When a response is received and the requests budget is 0 (header
    ``X-RateLimit-Remaining``) or the status is 429 (too many
    requests), the delay is the value read in the
    ``X-RateLimit-Reset-In`` header. Otherwise the delay is the header
    value divided by the budget.

    On response status 429 (too many requests) and 503 (service
    unavailable), the request is retried with a maximum of 3
    retries. If the delay wasn't read from the headers, an exponential
    delay is applied."""

    max_retries = 3
    max_delay = 30.0
    min_delay = 1.0

    def __init__(self, client: httpx.Client) -> None:
        self._lock = threading.Lock()
        self._last_request: float | None = None
        self._delay = 0.0
        self._client = client

    def close(self) -> None:
        self._client.close()

    def get(self, url: httpx.URL | str, **kwargs) -> httpx.Response:
        return self._call_method(self._client.get, url, **kwargs)

    def post(self, url: httpx.URL | str, **kwargs) -> httpx.Response:
        return self._call_method(self._client.post, url, **kwargs)

    def _wait(self) -> None:
        if self._last_request is None:
            return

        ellapsed = time.monotonic() - self._last_request
        remaining = self._delay - ellapsed

        if remaining > 0:
            time.sleep(remaining)

    def _call_method(
        self, method: Callable[..., httpx.Response], url: httpx.URL, **kwargs
    ) -> httpx.Response:
        with self._lock:
            for attempt in range(self.max_retries + 1):
                self._wait()

                try:
                    response = method(url, **kwargs)
                except httpx.TransportError as e:
                    self._last_request = time.monotonic()
                    if attempt == self.max_retries:
                        raise
                    logger.warning(f"Transport error, will retry: {e!r}")
                    self._delay = max(
                        self.min_delay, min(2.0**attempt, self.max_delay)
                    )
                    continue

                self._last_request = time.monotonic()
                delay = self._recommended_delay(response)
                if delay is None:
                    if response.status_code in (429, 503):
                        delay = 2.0**attempt
                    else:
                        delay = self.min_delay

                self._delay = max(self.min_delay, min(delay, self.max_delay))

                if response.status_code == 429:
                    logger.warning("Got rate-limited by ListenBrainz")

                retry = response.status_code in (429, 503)
                if not retry or attempt == self.max_retries:
                    return response
                response.close()

    @staticmethod
    def _recommended_delay(response: httpx.Response) -> float | None:
        try:
            budget = int(response.headers["X-RateLimit-Remaining"])
        except (KeyError, ValueError):
            budget = None

        window_end: float | None = None
        if "X-RateLimit-Reset-In" in response.headers:
            raw_window_end = response.headers["X-RateLimit-Reset-In"]
            try:
                window_end = float(raw_window_end)
            except ValueError:
                pass

        if window_end is not None:
            if budget == 0 or response.status_code == 429:
                return window_end
            return window_end / budget if budget is not None else None
        return None


class Listenbrainz(object):
    """ListenBrainz client.

    The ``submit_listen()`` and ``list_playlists_created_for_user()``
    method are thread safe.

    """

    token: str
    url: str

    user_name: Optional[str]

    def __init__(
        self,
        token: str,
        url: str,
        proxy_config: Any,
        *,
        validated_token_callback: Callable[None, None] | None,
    ) -> None:
        self.token = token
        self.url = url

        self.user_name = None  # initialized during token validation

        dist = distribution("Mopidy-Listenbrainz")
        self.client = get_http_client(
            proxy_config=proxy_config,
            user_agent=f"{dist.name}/{dist.version}",
        )

        self._token_validation_timer: threading.Timer | None = None
        self._validated_token_callback = validated_token_callback
        self._token_validated = False
        self._token_validation_attempts = 0

    def __del__(self):
        self.client.close()

    @property
    def token_validated(self) -> bool:
        return self._token_validated

    @token_validated.setter
    def token_validated(self, value: bool) -> None:
        if self._token_validated != value:
            self._token_validated = value
            if self._token_validated and self._validated_token_callback:
                self._validated_token_callback()

    def schedule_token_validation(self, *, delay: float = 1.0) -> None:
        logger.debug(f"Scheduling token validation in {delay}s")
        if self._token_validation_timer is not None:
            self._token_validation_timer.cancel()

        self._token_validation_timer = threading.Timer(
            delay, self.validate_token
        ).start()

    def cancel_token_validation(self) -> None:
        if self._token_validation_timer is not None:
            self._token_validation_timer.cancel()

    def validate_token(self) -> None:
        response = self.client.get(
            url=f"https://{self.url}{VALIDATE_TOKEN_ENDPOINT}",
            headers={
                "Authorization": f"Token {self.token}",
            },
        )

        self._token_validation_attempts += 1
        try:
            check_response_status(response)
            parsed_response = response.json()
        except (ConnectError, json.decoder.JSONDecodeError):
            logger.warning("Failed to connect to ListenBrainz service")

            if self._token_validation_attempts == MAX_TOKEN_VALIDATION_ATTEMPTS:
                raise RuntimeError(
                    "Aborting token validation after "
                    f"{MAX_TOKEN_VALIDATION_ATTEMPTS} attempts"
                )
            else:
                self.schedule_token_validation(
                    delay=2**self._token_validation_attempts
                )
                return
        except _RequestError:
            parsed_response = None
        else:
            self.user_name = parsed_response.get("user_name")

        if parsed_response is None:
            raise RuntimeError("Failed to validate token")

        if not parsed_response.get("valid"):
            raise RuntimeError("Token is not valid")

        logger.debug("Token validated")
        self.token_validated = True

    def submit_listen(
        self,
        track: str,
        artist: str,
        release: str = "",
        musicbrainz_id: str = "",
        now_playing: bool = False,
    ) -> None:
        if not self.token_validated:
            logger.warning("Skipping listen submit until token is validated")
            return

        if track == "" or artist == "":
            logger.debug("Won't submit listen for partially known track")
            return

        listen: Dict[str, Any] = {
            "track_metadata": {
                "track_name": track,
                "artist_name": artist,
                "release_name": release,
                "additional_info": {
                    "media_player": "Mopidy",
                    "submission_client": "Mopidy-Listenbrainz",
                    "submission_client_version": __version__,
                },
            },
        }

        if not now_playing:
            listen["listened_at"] = int(time.time())

        if musicbrainz_id:
            listen["track_metadata"]["additional_info"][
                "track_mbid"
            ] = musicbrainz_id

        payload = [listen]

        response = self.client.post(
            url=f"https://{self.url}{SUBMIT_LISTEN_ENDPOINT}",
            json={
                "listen_type": "single" if not now_playing else "playing_now",
                "payload": payload,
            },
            headers={
                "Authorization": f"Token {self.token}",
            },
        )
        try:
            check_response_status(response)
        except _RequestError:
            pass

    def list_playlists_created_for_user(self) -> List[PlaylistData]:
        """List all playlist data from the "created for" endpoint.

        The "created for" endpoint list recommendation playlists; It
        is defined in ``LIST_PLAYLIST_CREATED_FOR_ENDPOINT``."""
        if not self.token_validated:
            logger.warning("Skipping playlist collect until token is validated")
            return []

        if self.user_name is None:
            logger.warning("No playlist created for unknown user!")
            return []

        path = LIST_PLAYLIST_CREATED_FOR_ENDPOINT.format(user=self.user_name)
        response = self.client.get(
            url=f"https://{self.url}{path}",
            headers={
                "Authorization": f"Token {self.token}",
            },
        )
        try:
            check_response_status(response)
            parsed_response = response.json()
        except json.JSONDecodeError:
            logger.warn(
                "Failed to decode response %s %s",
                response.status_code,
                response.headers.get("content-type"),
            )
            return []
        except _RequestError:
            return []

        playlists: List[PlaylistData] = []
        found_playlists: List[str] = []
        for dto in parsed_response.get("playlists", []):
            playlist_dto = dto.get("playlist", {})
            playlist_identifier = playlist_dto.get("identifier")

            if playlist_identifier is None:
                logger.debug("Skipping playlist without identifier")
                continue

            if playlist_identifier in found_playlists:
                logger.warning(f"Duplicated playlist {playlist_identifier!r}")
                continue

            found_playlists.append(playlist_identifier)

            playlist_data = self._collect_playlist_data(playlist_identifier)
            if playlist_data is None:
                logger.warning(
                    f"Failed to build playlist {playlist_identifier!r}"
                )
                continue

            playlists.append(playlist_data)

        return playlists

    def _collect_playlist_data(
        self, playlist_identifier: str
    ) -> Optional[PlaylistData]:
        """Collect playlist data from a ListenBrainz playlist identifier.

        The ListenBrainz playlist identifier is a URL whose last path
        segment identifies the playlist. A playlist DTO is fetched
        from that identifier using ListenBrainz API.

        If the ListenBrainz playlist identifier doesn't match our
        expectations (see ``playlist_identifier_to_id()``), or the DTO
        hasn't the expected fields (``name``, ``date``), None is
        returned.

        MusicBrainz track identifiers are extracted from the tracks
        identifiers found in the DTO ``tracks`` field.

        """
        if not self.token_validated:
            return None

        playlist_id = playlist_identifier_to_id(playlist_identifier)
        if playlist_id is None:
            logger.warning(
                f"Failed to extract playlist id from {playlist_identifier}"
            )
            return None

        path = PLAYLIST_ENDPOINT.format(playlist_id=playlist_id)
        response = self.client.get(
            url=f"https://{self.url}{path}",
            headers={
                "Authorization": f"Token {self.token}",
            },
        )
        try:
            check_response_status(response)
            parsed_response = response.json()
        except json.JSONDecodeError:
            logger.warn(
                "Failed to decode response %s %s",
                response.status_code,
                response.headers.get("content-type"),
            )
            return None
        except _RequestError:
            return None

        dto = parsed_response.get("playlist", {})
        name = dto.get("title")
        if name is None:
            logger.debug(f"Unable to read a name from playlist {playlist_id!r}")
            return None
        try:
            creation_date = datetime.datetime.fromisoformat(dto.get("date"))
        except (ValueError, TypeError):
            logger.warning(f"Failed to parse date for playlist {playlist_id!r}")
            return None
        track_mbids = []
        for track_dto in dto.get("track", []):  # not tracks!
            track_identifiers: Union[str, list[str]] = track_dto.get(
                "identifier", {}
            )
            if isinstance(track_identifiers, str):
                track_identifiers = [track_identifiers]

            for track_identifier in track_identifiers:
                track_mbid = track_identifier_to_mbid(track_identifier)
                if track_mbid is None:
                    logger.debug(
                        f"Failed to identify MBID from {track_identifier!r}"
                    )
                    continue
                else:
                    track_mbids.append(track_mbid)
                    break

        if len(track_mbids) == 0:
            logger.debug(
                f"No MBID found for tracks of playlist {playlist_id!r}"
            )
            return None

        return PlaylistData(
            playlist_id, name, track_mbids, int(creation_date.timestamp())
        )
