from __future__ import annotations

import asyncio
import dataclasses
import platform
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx2
import pytest

from nohead import AsyncNohead, Nohead, NoheadError, __version__
from nohead._async._client import AsyncAPIClient

from .conftest import (
    LAST_PAGE,
    Make,
    json_response,
    make_async,
    make_sync,
    raw,
    record,
    resolve,
)


def test_needs_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOHEAD_API_KEY", "")
    with pytest.raises(NoheadError):
        Nohead()


def test_reads_the_key_and_the_url_from_the_environment_as_the_cli_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOHEAD_API_KEY", "nohead_sk_env")
    monkeypatch.setenv("NOHEAD_API_URL", "http://localhost:3000/")
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return json_response(200, record("rec_1"))

    client = Nohead(http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    client.records.get("rec_1")
    assert str(seen[0].url) == "http://localhost:3000/v1/records/rec_1"
    assert seen[0].headers["authorization"] == "Bearer nohead_sk_env"
    assert AsyncNohead()._client.settings.base_url == "http://localhost:3000"


async def test_takes_the_base_url_from_its_option(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOHEAD_API_URL", "https://env.test")
    nohead, calls = make([json_response(200, record("rec_1"))], base_url="https://api.test")
    await resolve(nohead.records.get("rec_1"))
    assert str(calls.calls[0].url) == "https://api.test/v1/records/rec_1"


def test_defaults_to_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOHEAD_API_URL", "")
    assert Nohead(api_key="nohead_sk_x")._client.settings.base_url == "https://api.nohead.io"


def test_names_nohead_api_url_when_it_is_not_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOHEAD_API_URL", "api.nohead.io")
    with pytest.raises(NoheadError, match=r"^NOHEAD_API_URL must be an http or https URL$"):
        Nohead(api_key="k")


def test_identifies_itself() -> None:
    nohead, calls = make_sync([json_response(200, record("rec_1"))], headers={"X-Extra": "yes"})
    nohead.records.get("rec_1")
    headers = calls.calls[0].headers
    assert headers["nohead-client"] == f"sdk-python/{__version__}"
    assert (
        headers["user-agent"] == f"nohead-python/{__version__} python/{platform.python_version()}"
    )
    assert headers["accept"] == "application/json"
    assert headers["x-extra"] == "yes"


def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert __version__ == pyproject["project"]["version"]


ME = json_response(
    200,
    {
        "object": "principal",
        "type": "api_key",
        "user": None,
        "api_key": {
            "id": "key_1",
            "name": "CI",
            "scopes": [],
            "published_only": False,
            "project_id": "prj_9",
            "expires_at": None,
            "collections": None,
        },
    },
)


async def test_looks_up_the_project_once(make: Make) -> None:
    nohead, calls = make([ME, LAST_PAGE], project_id=None)
    await resolve(nohead.collections.list())
    await resolve(nohead.assets.list())
    assert [c.url.path for c in calls.calls] == [
        "/v1/me",
        "/v1/projects/prj_9/collections",
        "/v1/projects/prj_9/assets",
    ]


def test_without_a_project_key() -> None:
    me = json_response(200, {"object": "principal", "type": "user", "user": None, "api_key": None})
    nohead, _ = make_sync([me], project_id=None)
    with pytest.raises(NoheadError, match="not a project API key: pass project_id"):
        nohead.collections.list()


async def test_names_the_project_it_is_given_as_a_connection_needs(make: Make) -> None:
    nohead, calls = make([LAST_PAGE], project_id="prj_7")
    await resolve(nohead.records.list("posts"))
    await resolve(nohead.with_options(timeout=5).collections.list())
    assert [c.headers.get("nohead-project") for c in calls.calls] == ["prj_7", "prj_7"]


async def test_lists_a_connections_projects_and_organizations_without_one(make: Make) -> None:
    nohead, calls = make([LAST_PAGE], api_key="access_token", project_id=None)
    await resolve(nohead.projects.list())
    await resolve(nohead.organizations.list())
    assert [c.url.path for c in calls.calls] == ["/v1/projects", "/v1/organizations"]


async def test_asks_an_api_key_function_for_the_current_key_before_each_request(
    make: Make,
) -> None:
    keys = iter(["token_1", "token_2"])
    nohead, calls = make([json_response(200, record("rec_1"))] * 2, api_key=lambda: next(keys))
    await resolve(nohead.records.get("rec_1"))
    await resolve(nohead.with_options(timeout=5).records.get("rec_1"))
    assert [c.headers["authorization"] for c in calls.calls] == [
        "Bearer token_1",
        "Bearer token_2",
    ]


async def test_an_async_client_awaits_an_async_api_key_function() -> None:
    async def key() -> str:
        return "token_1"

    nohead, calls = make_async([json_response(200, record("rec_1"))], api_key=key)
    await nohead.records.get("rec_1")
    assert calls.calls[0].headers["authorization"] == "Bearer token_1"


def test_a_sync_client_names_an_async_api_key_function() -> None:
    async def key() -> str:
        return "token_1"

    nohead, calls = make_sync([], api_key=key)
    with pytest.raises(NoheadError, match="needs AsyncNohead"):
        nohead.records.get("rec_1")
    assert calls.calls == []


def refused() -> str:
    raise RuntimeError("refresh refused")


@pytest.mark.parametrize(("api_key", "error"), [(refused, RuntimeError), (lambda: "", NoheadError)])
async def test_sends_nothing_when_the_api_key_function_fails(
    make: Make, api_key: Any, error: type[Exception]
) -> None:
    nohead, calls = make([], api_key=api_key)
    with pytest.raises(error):
        await resolve(nohead.records.get("rec_1"))
    assert calls.calls == []


def test_with_options_shares_the_connection() -> None:
    nohead, calls = make_sync([json_response(200, record("rec_1"))])
    faster = nohead.with_options(timeout=5, headers={"X-Job": "import"})
    faster.records.get("rec_1")
    assert faster._client.http is nohead._client.http
    assert faster._client.settings == dataclasses.replace(
        nohead._client.settings, timeout=5, headers={"X-Job": "import"}
    )
    assert calls.calls[0].headers["x-job"] == "import"


@pytest.mark.parametrize("client", [Nohead, AsyncNohead])
async def test_closes_its_connections_on_leaving_its_context(client: type[Any]) -> None:
    async with AsyncExitStack() as stack:
        nohead = client(api_key="nohead_sk_x")
        if isinstance(nohead, AsyncNohead):
            await stack.enter_async_context(nohead)
        else:
            stack.enter_context(nohead)
        assert not nohead._client.http.is_closed
    assert nohead._client.http.is_closed


async def test_leaves_a_given_http_client_open(make: Make) -> None:
    nohead, _ = make([])
    await resolve(nohead.close())
    assert not nohead._client.http.is_closed


class OldClient:
    """A client of httpx, which the SDK used before httpx2."""

    __module__ = "httpx"


@pytest.mark.parametrize(
    ("client", "given", "message"),
    [
        (Nohead, OldClient, "httpx2.Client, not httpx.OldClient"),
        (AsyncNohead, OldClient, "httpx2.AsyncClient, not httpx.OldClient"),
        (AsyncNohead, httpx2.Client, "httpx2.AsyncClient, not httpx2.Client"),
    ],
)
def test_refuses_an_http_client_it_cannot_use(
    client: type[Any], given: type[Any], message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        client(api_key="nohead_sk_x", http_client=given())


@pytest.mark.parametrize("client", [Nohead, AsyncNohead])
def test_refuses_an_empty_api_key_whatever_the_environment_has(
    client: type[Nohead | AsyncNohead], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOHEAD_API_KEY", "nohead_sk_env")
    with pytest.raises(NoheadError, match=r"^Missing API key: the api_key given is empty$"):
        client(api_key="")


def test_other_empty_options_count_as_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOHEAD_API_KEY", "nohead_sk_env")
    monkeypatch.setenv("NOHEAD_API_URL", "https://env.test")
    nohead, calls = make_sync([ME, LAST_PAGE], api_key=None, base_url="", project_id="")
    nohead.collections.list()
    assert [str(c.url) for c in calls.calls] == [
        "https://env.test/v1/me",
        "https://env.test/v1/projects/prj_9/collections",
    ]
    assert calls.calls[0].headers["authorization"] == "Bearer nohead_sk_env"


def test_removes_every_trailing_slash_of_the_base_url() -> None:
    assert Nohead(api_key="k", base_url="http://localhost:3000///")._client.settings.base_url == (
        "http://localhost:3000"
    )


@pytest.mark.parametrize(
    "base_url",
    ["ftp://api.test", "api.nohead.io", "localhost:3000", "http://", "https:///v1", "http://[::1"],
)
def test_refuses_a_base_url_that_is_not_http(base_url: str) -> None:
    for client in (Nohead, AsyncNohead):
        with pytest.raises(NoheadError, match=r"^base_url must be an http or https URL$"):
            client(api_key="k", base_url=base_url)


def fresh(response: httpx2.Response) -> httpx2.Response:
    """A copy of a reply to send: a response object can be sent only once."""
    return httpx2.Response(response.status_code, headers=response.headers, content=response.content)


class ProjectAsks:
    """Counts the async calls that ask for the project; `all_asked` waits until
    `expected` have."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, expected: int) -> None:
        self.count = 0
        self.expected = expected
        self.event = asyncio.Event()
        project_id = AsyncAPIClient.project_id

        async def ask(client: AsyncAPIClient) -> str:
            self.count += 1
            if self.count == expected:
                self.event.set()
            return await project_id(client)

        monkeypatch.setattr(AsyncAPIClient, "project_id", ask)

    async def all_asked(self) -> None:
        try:
            await asyncio.wait_for(self.event.wait(), 5)
        except TimeoutError:
            message = f"only {self.count} of {self.expected} calls asked for the project"
            raise AssertionError(message) from None


async def test_calls_at_the_same_time_share_one_project_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    asks = ProjectAsks(monkeypatch, 3)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/me":
            await asks.all_asked()  # the lookup ends only once every call waits for it
        return fresh(ME if request.url.path == "/v1/me" else LAST_PAGE)

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    nohead = AsyncNohead(api_key="k", base_url="https://api.test", http_client=http)
    copy = nohead.with_options(timeout=5)
    await asyncio.gather(nohead.collections.list(), nohead.webhooks.list(), copy.collections.list())
    assert seen.count("/v1/me") == 1
    await copy.collections.list()
    assert seen.count("/v1/me") == 1


class CountedLock:
    """A lock that counts the threads that come to it, before they wait for it."""

    def __init__(self, lock: Any, arrived: threading.Semaphore) -> None:
        self.lock = lock
        self.arrived = arrived

    def __enter__(self) -> Any:
        self.arrived.release()
        return self.lock.__enter__()

    def __exit__(self, *exc: Any) -> Any:
        return self.lock.__exit__(*exc)


def test_threads_share_one_project_lookup() -> None:
    seen: list[str] = []
    arrived = threading.Semaphore(0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/me":
            # The lookup ends only once every thread is waiting for it.
            for _ in range(3):
                assert arrived.acquire(timeout=5), "the threads didn't all wait for the lookup"
        return fresh(ME if request.url.path == "/v1/me" else LAST_PAGE)

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    nohead = Nohead(api_key="k", base_url="https://api.test", http_client=http)
    project = nohead._client._project
    project._lock = CountedLock(project._lock, arrived)  # pyright: ignore[reportAttributeAccessIssue]
    copy = nohead.with_options(timeout=5)
    with ThreadPoolExecutor(3) as pool:
        for future in [
            pool.submit(nohead.collections.list),
            pool.submit(nohead.webhooks.list),
            pool.submit(copy.collections.list),
        ]:
            future.result()
    assert seen.count("/v1/me") == 1


async def test_looks_up_the_project_again_after_a_failure(make: Make) -> None:
    nohead, calls = make(
        [raw(json_response(500, {})), ME, LAST_PAGE], project_id=None, max_retries=0
    )
    with pytest.raises(NoheadError):
        await resolve(nohead.collections.list())
    await resolve(nohead.collections.list())
    assert [c.url.path for c in calls.calls] == [
        "/v1/me",
        "/v1/me",
        "/v1/projects/prj_9/collections",
    ]


async def test_calls_at_the_same_time_share_a_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    asks = ProjectAsks(monkeypatch, 2)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        await asks.all_asked()
        return httpx2.Response(401, json={"error": {"type": "authentication_error"}})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    nohead = AsyncNohead(api_key="k", base_url="https://api.test", http_client=http)
    results = await asyncio.gather(
        nohead.collections.list(), nohead.webhooks.list(), return_exceptions=True
    )
    for result in results:
        if isinstance(result, AssertionError):
            raise result
    assert [type(result).__name__ for result in results] == ["AuthenticationError"] * 2
    assert seen == ["/v1/me"]
