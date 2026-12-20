from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin

from aiohttp import ClientError, ClientResponse, ContentTypeError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    MAX_SEARCH_PAGES,
    REQUEST_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
    RETRY_DELAY_SECONDS,
    SEARCH_PAGE_SIZE,
)

_LOGGER = logging.getLogger(__name__)
_HEADER_API_KEY = "x-api-key"

# MIME-types die een browser direct kan tonen.
WEB_IMAGE_MIME_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
)


class ImmichHomeAssistantHub:
    """Client voor communicatie met de Immich API."""

    def __init__(self, hass: HomeAssistant, host: str, api_key: str) -> None:
        self.hass = hass
        self.host = host.rstrip("/")
        self.api_key = api_key
        self._session = async_get_clientsession(hass)
        self.last_success: datetime | None = None
        self.last_error: str | None = None

    @property
    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", _HEADER_API_KEY: self.api_key}

    def _url(self, path: str) -> str:
        return urljoin(f"{self.host}/", path.lstrip("/"))

    def _record_success(self) -> None:
        self.last_success = datetime.now(UTC)
        self.last_error = None

    def _record_error(self, error: Exception | str) -> None:
        self.last_error = str(error)

    async def _raise_for_status(self, response: ClientResponse) -> None:
        if response.status in (401, 403):
            raise InvalidAuth("Immich heeft de API-sleutel geweigerd")
        if response.status < 200 or response.status >= 300:
            body = (await response.text())[:500]
            raise ApiError(f"Immich HTTP {response.status}: {body}", response.status)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        """JSON-verzoek; bij een tijdelijke storing (time-out, verbinding, 5xx)
        nog één keer proberen. Alle gebruikte verzoeken zijn idempotent."""
        for attempt in range(1 + REQUEST_RETRIES):
            try:
                return await self._request_json_once(method, path, json=json, params=params)
            except (CannotConnect, ApiError) as error:
                if attempt >= REQUEST_RETRIES or not _is_transient(error):
                    raise
                _LOGGER.debug("Tijdelijke fout bij %s, opnieuw: %s", path, error)
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        raise AssertionError("onbereikbaar")

    async def _request_json_once(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                async with self._session.request(
                    method,
                    self._url(path),
                    headers=self._headers,
                    json=json,
                    params=params,
                ) as response:
                    await self._raise_for_status(response)
                    result = await response.json()
        except InvalidAuth:
            raise
        except ApiError as error:
            self._record_error(error)
            raise
        except (TimeoutError, ClientError, ContentTypeError, ValueError) as error:
            self._record_error(error)
            raise CannotConnect(f"Immich is niet bereikbaar: {error}") from error
        self._record_success()
        return result

    async def authenticate(self) -> bool:
        """Controleer de ingestelde API-sleutel."""
        data = await self._request_json("POST", "api/auth/validateToken")
        if not isinstance(data, dict) or not data.get("authStatus"):
            raise InvalidAuth("Ongeldige Immich API-sleutel")
        return True

    async def get_my_user_info(self) -> dict[str, Any]:
        result = await self._request_json("GET", "api/users/me")
        if not isinstance(result, dict):
            raise ApiError("Onverwachte response van /api/users/me")
        return result

    async def get_asset_info(self, asset_id: str) -> dict[str, Any]:
        result = await self._request_json("GET", f"api/assets/{asset_id}")
        if not isinstance(result, dict):
            raise ApiError("Onverwachte assetresponse")
        return result

    # ------------------------------------------------------------------ zoeken

    async def search_images(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Doorzoek alle pagina's van /api/search/metadata naar foto's.

        `filters` gebruikt het `filter`-object van Immich (sinds 3.2, verplicht
        richting v5), bijv. {"isFavorite": {"eq": True}}. Pagineren gaat via
        `cursor`/`nextCursor`; `page`/`nextPage` is verouderd.
        """
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        pages = 0
        while True:
            pages += 1
            if pages > MAX_SEARCH_PAGES:
                _LOGGER.warning(
                    "Zoekopdracht afgebroken na %s pagina's (%s foto's)",
                    MAX_SEARCH_PAGES,
                    len(items),
                )
                break
            body: dict[str, Any] = {
                "size": SEARCH_PAGE_SIZE,
                "withExif": True,
                "withPeople": True,
                "filter": {"type": {"eq": "IMAGE"}, **filters},
            }
            if cursor:
                body["cursor"] = cursor
            result = await self._request_json("POST", "api/search/metadata", json=body)
            if not isinstance(result, dict):
                raise ApiError("Onverwachte zoekresponse")
            assets = result.get("assets")
            if not isinstance(assets, dict):
                raise ApiError("Onverwachte zoekresponse")
            items.extend(
                item
                for item in assets.get("items", [])
                if isinstance(item, dict) and item.get("type") == "IMAGE"
            )
            next_cursor = assets.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return items

    async def list_favorite_images(self) -> list[dict[str, Any]]:
        return await self.search_images({"isFavorite": {"eq": True}})

    async def list_tagged_images(
        self, tag_id: str, *, favorites_only: bool = False
    ) -> list[dict[str, Any]]:
        filters: dict[str, Any] = {"tagIds": {"all": [tag_id]}}
        if favorites_only:
            filters["isFavorite"] = {"eq": True}
        return await self.search_images(filters)

    async def list_tags(self) -> list[dict[str, Any]]:
        result = await self._request_json("GET", "api/tags")
        if not isinstance(result, list):
            raise ApiError("Onverwachte tagresponse")
        return [tag for tag in result if isinstance(tag, dict)]

    async def list_all_albums(self) -> list[dict[str, Any]]:
        result = await self._request_json("GET", "api/albums")
        if not isinstance(result, list):
            raise ApiError("Onverwachte albumresponse")
        return [album for album in result if isinstance(album, dict)]

    async def list_album_images(
        self, album_id: str, *, tag_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Foto's van een album (optioneel alleen met één tag).

        Sinds Immich 3 geeft GET /api/albums/{id} geen assets meer terug; zoeken
        met albumIds wel (en dan meteen met EXIF en personen).
        """
        filters: dict[str, Any] = {"albumIds": {"any": [album_id]}}
        if tag_id:
            filters["tagIds"] = {"all": [tag_id]}
        return await self.search_images(filters)

    async def list_images_taken_between(
        self, after: datetime, before: datetime
    ) -> list[dict[str, Any]]:
        """Foto's met een opnametijd in [after, before)."""
        return await self.search_images(
            {
                "takenAt": {
                    "gte": after.astimezone(UTC).isoformat(),
                    "lt": before.astimezone(UTC).isoformat(),
                }
            }
        )

    # --------------------------------------------------------------- download

    async def _download_binary(
        self, path: str, params: dict[str, str] | None = None
    ) -> tuple[bytes, str]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                async with self._session.get(
                    self._url(path),
                    headers={_HEADER_API_KEY: self.api_key},
                    params=params,
                    allow_redirects=True,
                ) as response:
                    await self._raise_for_status(response)
                    content_type = response.content_type
                    if content_type not in WEB_IMAGE_MIME_TYPES:
                        raise ApiError(
                            f"Niet-ondersteund MIME-type: {content_type}"
                        )
                    image = await response.read()
        except InvalidAuth:
            raise
        except ApiError as error:
            self._record_error(error)
            raise
        except (TimeoutError, ClientError) as error:
            self._record_error(error)
            raise CannotConnect(
                f"Afbeelding kon niet worden opgehaald: {error}"
            ) from error
        if not image:
            raise ApiError("Immich gaf een lege afbeelding terug")
        self._record_success()
        return image, content_type

    async def download_asset_preview(self, asset_id: str) -> tuple[bytes, str]:
        """Middelgrote versie (ca. 1440 px), geschikt voor dashboards."""
        return await self._download_binary(
            f"api/assets/{asset_id}/thumbnail", {"size": "preview", "edited": "true"}
        )

    async def download_asset_fullsize(self, asset_id: str) -> tuple[bytes, str]:
        """Volledige resolutie in een browservriendelijk formaat."""
        return await self._download_binary(
            f"api/assets/{asset_id}/thumbnail", {"size": "fullsize", "edited": "true"}
        )

    async def download_asset(self, asset_id: str) -> tuple[bytes, str]:
        return await self._download_binary(f"api/assets/{asset_id}/original")


class CannotConnect(HomeAssistantError):
    """Immich kan tijdelijk niet worden bereikt."""


class InvalidAuth(HomeAssistantError):
    """De API-sleutel is ongeldig."""


class ApiError(HomeAssistantError):
    """Immich gaf een ongeldige of onverwachte response terug."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _is_transient(error: Exception) -> bool:
    """Time-outs, verbindingsfouten en 5xx zijn het opnieuw proberen waard."""
    if isinstance(error, CannotConnect):
        return True
    return isinstance(error, ApiError) and error.status is not None and error.status >= 500
