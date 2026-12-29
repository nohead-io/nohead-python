# pyright: reportPrivateUsage=false
"""The HTTP core of the async client: requests, retries, errors and pages.

src/nohead/_sync is generated from this package by scripts/unasync.py: edit
the async code and run `uv run python scripts/unasync.py`.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import Any, TypeVar

import httpx2

from .. import _base
from .._errors import (
    APIConnectionError,
    APITimeoutError,
    NoheadError,
    UploadError,
    api_error,
)
from .._generated.operations import OPERATIONS
from .._pagination import AsyncPage, AsyncPaginator, start_async_pages
from .._uploads import UploadSource, aiter_file
from ..models import ListMeta, Principal
from ..types import IfMatch, RichText

T = TypeVar("T")
M = TypeVar("M")


class AsyncAPIClient:
    def __init__(self, settings: _base.Settings, http: httpx2.AsyncClient | None) -> None:
        self.settings = settings
        if http is None:
            self.http = httpx2.AsyncClient()
        else:
            self.http = _base.checked_client(http, httpx2.AsyncClient)
        self.owns_http = http is None
        self._project = _base.AsyncOnce(settings.project_id)

    def copy(self, settings: _base.Settings) -> AsyncAPIClient:
        """The same connection pool and project (and its lookup), other settings."""
        client = AsyncAPIClient(settings, self.http)
        client.owns_http = False
        client._project = self._project
        return client

    async def close(self) -> None:
        if self.owns_http:
            await self.http.aclose()

    async def project_id(self) -> str:
        """The API key's project, from `GET /v1/me` the first time: calls that need it
        at the same time share one lookup."""
        return await self._project.get(self._look_up_project)

    async def api_key(self) -> str:
        """The key, from the api_key function when given one, which may raise."""
        key = self.settings.api_key
        if isinstance(key, str):
            return key
        key = key()
        key = await key if inspect.isawaitable(key) else key  # unasync: drop
        return _base.checked_key(key)

    async def _look_up_project(self) -> str:
        me = await self.request("me_get", cast=Principal)
        if me.api_key is None:
            raise NoheadError("The credentials are not a project API key: pass project_id")
        return me.api_key.project_id

    async def request(
        self,
        operation: str,
        *,
        cast: type[T] | Any,
        path: Mapping[str, str | int] | None = None,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
        change_note: str | None = None,
        if_match: IfMatch | None = None,
        rich_text: RichText | None = None,
    ) -> T:
        response = await self.send(
            operation,
            path=path,
            query=query,
            body=body,
            idempotency_key=idempotency_key,
            change_note=change_note,
            if_match=if_match,
            rich_text=rich_text,
        )
        return _base.validate(cast, _base.parse(response))

    def paginate(
        self,
        operation: str,
        *,
        item: type[T] | Any,
        meta: type[M] = ListMeta,
        path: Mapping[str, str | int] | None = None,
        query: Mapping[str, Any] | None = None,
        rich_text: RichText | None = None,
    ) -> AsyncPaginator[T, Any]:
        """A list operation as pages of `item`."""
        params = dict(query or {})

        async def fetch(cursor: str | None) -> AsyncPage[T, Any]:
            response = await self.send(
                operation, path=path, query={**params, "cursor": cursor}, rich_text=rich_text
            )
            data = _base.list_body(response)
            items: list[T] = [_base.validate(item, raw) for raw in data["data"]]
            return AsyncPage(items, _base.validate(meta, data["meta"]), fetch)

        return start_async_pages(fetch, params.pop("cursor", None))

    async def send(
        self,
        operation: str,
        *,
        path: Mapping[str, str | int] | None = None,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
        change_note: str | None = None,
        if_match: IfMatch | None = None,
        rich_text: RichText | None = None,
    ) -> httpx2.Response:
        """Sends one operation, retrying as the README describes; returns the successful
        response."""
        method, template = OPERATIONS[operation]
        values = dict(path or {})
        if "{project_id}" in template and "project_id" not in values:
            values["project_id"] = await self.project_id()
        settings = self.settings
        url = _base.url(settings, template, values)
        headers = _base.headers(
            settings,
            method,
            api_key=await self.api_key(),
            has_body=body is not None,
            idempotency_key=idempotency_key,
            change_note=change_note,
            if_match=if_match,
        )
        content = None if body is None else _base.encode(body)
        params = _base.query(
            {**(query or {}), "rich_text": _base.rich_text(settings, operation, rich_text)}
        )

        attempt = 0
        while True:
            try:
                response = await self.http.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    content=content,
                    timeout=settings.timeout,
                    follow_redirects=False,
                )
            except _base.TRANSPORT_ERRORS as error:
                failure = _connection_error(error, settings.timeout, url)
                if attempt >= settings.max_retries or not _retryable(error):
                    raise failure from error
                delay = _base.backoff(attempt)
                _base.notify_retry(
                    settings, attempt, delay, _base.full_url(url, params), error=failure
                )
                await asyncio.sleep(delay)
                attempt += 1
                continue

            _base.warn(settings, operation, response)
            if response.is_success:
                return response
            error = api_error(response.status_code, _base.parse(response), response.headers)
            delay = _base.retry_delay(error, attempt, settings.max_retries)
            if delay is None:
                raise error
            _base.notify_retry(
                settings,
                attempt,
                delay,
                _base.full_url(url, params),
                status=response.status_code,
                error=error,
            )
            await asyncio.sleep(delay)
            attempt += 1

    async def put_upload(
        self, url: str, method: str, headers: Mapping[str, str], source: UploadSource
    ) -> httpx2.Response:
        """Sends a file to a presigned storage URL (no API credentials). Raises
        UploadError when the bytes don't reach storage; returns storage's answer."""
        settings = self.settings
        retries = settings.max_retries if source.replayable else 0
        attempt = 0
        while True:
            failed: dict[str, Any]
            try:
                response = await self.http.request(
                    method,
                    url,
                    headers=_base.merge_headers(headers, {"Content-Length": str(source.byte_size)}),
                    content=aiter_file(source),
                    timeout=settings.timeout,
                    follow_redirects=False,
                )
                if response.status_code not in _base.RETRYABLE_STATUSES or attempt >= retries:
                    return response
                failed = {"status": response.status_code}
            except _base.TRANSPORT_ERRORS as error:
                failure = _connection_error(error, settings.timeout, url)
                if attempt >= retries or not _retryable(error):
                    raise UploadError(f"Could not upload {source.filename}: {failure}") from failure
                failed = {"error": failure}
            delay = _base.backoff(attempt)
            _base.notify_retry(settings, attempt, delay, url, **failed)
            await asyncio.sleep(delay)
            attempt += 1


def _retryable(error: httpx2.RequestError) -> bool:
    return isinstance(error, _base.RETRYABLE_TRANSPORT_ERRORS)


def _connection_error(error: httpx2.RequestError, timeout: float, url: str) -> NoheadError:
    """The SDK's error for `error`, with `error` as its cause."""
    failure = _failure(error, timeout, url)
    failure.__cause__ = error
    return failure


def _failure(error: httpx2.RequestError, timeout: float, url: str) -> NoheadError:
    if not _retryable(error):
        # The request itself can't be sent (an unsupported URL scheme, say): not a
        # connection problem.
        return NoheadError(f"Could not send the request: {error}")
    host = httpx2.URL(url).host
    if isinstance(error, httpx2.TimeoutException):
        return APITimeoutError(f"The request to {host} timed out after {timeout} s")
    if isinstance(error, httpx2.DecodingError):
        return APIConnectionError(f"The response from {host} could not be read: {error}")
    return APIConnectionError(f"Could not reach {host}: {error}")
