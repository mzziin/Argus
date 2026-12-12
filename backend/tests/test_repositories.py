import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.integrations.github import (
    GitHubClient,
    GitHubUnavailable,
    parse_repository_url,
)
from app.main import app
from app.modules.indexing.service import SnapshotIngestor
from app.modules.repositories import service
from tests.auth_helpers import api_client, register

SHA = "ab" * 20


@pytest.fixture(autouse=True)
def pause_ingestion(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pause(_ingestor: SnapshotIngestor, _ingestion_id: UUID) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(SnapshotIngestor, "run", pause)


def repository_id() -> int:
    return uuid4().int % 2**62


def metadata(repo_id: int, name: str, default: str = "main") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": repo_id,
            "full_name": name,
            "default_branch": default,
            "private": False,
        },
    )


def branch(name: str) -> httpx.Response:
    return httpx.Response(200, json={"name": name, "commit": {"sha": SHA}})


@asynccontextmanager
async def repository_api(
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        api_client() as client,
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream,
    ):
        app.state.repositories.github = GitHubClient(upstream)
        yield client


async def token(client: httpx.AsyncClient) -> dict[str, str]:
    result = await client.post("/auth/login", json=await register(client))
    assert result.status_code == 200
    return {"Authorization": f"Bearer {result.json()['access_token']}"}


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/owner/repo",
        "https://github.com.evil.invalid/owner/repo",
        "https://user@github.com/owner/repo",
        "https://github.com:443/owner/repo",
        "https://github.com/owner/repo/extra",
        "https://github.com/owner/repo?x=1",
        "https://github.com/owner/repo#x",
        "https://github.com/owner/..",
        "https://github.com/owner/%2e%2e",
    ],
)
def test_rejects_unsafe_repository_urls(url: str) -> None:
    with pytest.raises(ValueError):
        parse_repository_url(url)


def test_clone_suffix_does_not_count_toward_repository_name_length() -> None:
    name = "a" * 100
    assert parse_repository_url(f"https://github.com/owner/{name}.git/").name == name
    with pytest.raises(ValueError):
        parse_repository_url(f"https://github.com/owner/{name}a")


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.invalid/repositories/1",
        "http://api.github.com/repositories/1",
        "https://api.github.com/user",
        "https://api.github.com/repositories/1?foo=bar",
        "/repositories/1",
    ],
)
def test_metadata_redirect_scope_and_limit(location: str) -> None:
    requests = []

    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(301, headers={"Location": location})

    async def check() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
            with pytest.raises(GitHubUnavailable):
                await GitHubClient(client).metadata(
                    parse_repository_url("https://github.com/owner/repo")
                )
        assert len(requests) == (4 if location.startswith("/") else 1)

    asyncio.run(check())


def test_discover_paginates_and_add_resolves_an_off_page_branch(
    migrated_database: str,
) -> None:
    repo_id = repository_id()
    name = f"Owner/Project-{repo_id}"
    url = f"https://github.com/{name}"
    path = f"/repos/{name}"
    branches_path = f"/repositories/{repo_id}/branches"
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "api.github.com"
        assert "Authorization" not in request.headers
        assert app.state.session_factory.kw["bind"].pool.checkedout() == 0
        if request.url.path.lower() == path.lower():
            return metadata(repo_id, name)
        if request.url.path == branches_path:
            assert request.url.params["per_page"] == "30"
            if request.url.params["page"] == "1":
                headers = {"Link": '<https://untrusted.invalid/?page=99>; rel="next"'}
                return httpx.Response(200, json=[{"name": "main"}], headers=headers)
            assert request.url.params["page"] == "2"
            return httpx.Response(200, json=[{"name": "preview"}])
        if request.url.path == branches_path + "/main":
            return branch("main")
        assert request.url.raw_path.endswith(b"/branches/release%2Foff-page")
        return branch("release/off-page")

    async def check() -> None:
        async with repository_api(handle) as client:
            assert (
                await client.get("/repositories/discover", params={"url": url})
            ).status_code == 401
            assert (
                await client.post("/repositories", json={"url": url})
            ).status_code == 401
            auth = await token(client)
            bad = await client.get(
                "/repositories/discover", params={"url": url, "page": 0}, headers=auth
            )
            assert bad.status_code == 422
            assert not requests
            first = await client.get(
                "/repositories/discover",
                params={"url": url.lower() + ".git/"},
                headers=auth,
            )
            last = await client.get(
                "/repositories/discover", params={"url": url, "page": 2}, headers=auth
            )
            assert first.json() == {
                "canonical_url": url,
                "default_branch": "main",
                "branches": ["main"],
                "next_page": 2,
            }
            assert (
                last.json()["branches"] == ["preview"]
                and last.json()["next_page"] is None
            )
            assert (await client.get("/repositories", headers=auth)).json() == []
            default = await client.post(
                "/repositories", json={"url": url}, headers=auth
            )
            explicit = await client.post(
                "/repositories",
                json={"url": url, "branch": "release/off-page"},
                headers=auth,
            )
            assert default.status_code == explicit.status_code == 202
            assert default.json()["branch"] == "main"
            assert explicit.json()["branch"] == "release/off-page"
            assert (
                explicit.json()["target_sha"] == SHA
                and explicit.json()["index_ready"] is False
            )
            assert sum(item.url.path == branches_path for item in requests) == 2

    asyncio.run(check())


def test_rename_preserves_association_and_url_reuse_creates_a_distinct_identity(
    migrated_database: str,
) -> None:
    repo_id = repository_id()
    old = f"Owner/Old-{repo_id}"
    new = f"NewOwner/New-{repo_id}"
    old_url = f"https://github.com/{old}"
    new_url = f"https://github.com/{new}"
    mode = "initial"

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/branches/" in path:
            return branch(path.rsplit("/", 1)[-1])
        if path == f"/repositories/{repo_id}" or path == f"/repos/{new}":
            return metadata(repo_id, new, "new-default")
        assert path == f"/repos/{old}"
        if mode == "rename":
            return httpx.Response(301, headers={"Location": f"/repositories/{repo_id}"})
        return metadata(repo_id if mode == "initial" else repo_id + 1, old)

    async def check() -> None:
        nonlocal mode
        async with repository_api(handle) as client:
            auth = await token(client)
            first = await client.post(
                "/repositories", json={"url": old_url}, headers=auth
            )
            assert first.status_code == 202
            first_id = first.json()["association_id"]
            mode = "rename"
            renamed = await client.post(
                "/repositories", json={"url": old_url, "branch": "main"}, headers=auth
            )
            assert renamed.status_code == 202
            assert renamed.json()["association_id"] == first_id
            assert renamed.json()["canonical_url"] == new_url
            assert renamed.json()["branch"] == "main"
            new_default = await client.post(
                "/repositories", json={"url": new_url}, headers=auth
            )
            assert new_default.status_code == 202
            assert new_default.json()["branch"] == "new-default"
            assert new_default.json()["association_id"] != first_id

            mode = "reused"
            second = await client.post(
                "/repositories", json={"url": old_url}, headers=auth
            )
            assert second.status_code == 202
            assert second.json()["association_id"] != first_id
            listed = {
                item["association_id"]: item
                for item in (await client.get("/repositories", headers=auth)).json()
            }
            assert listed[first_id]["available"] is False
            assert listed[first_id]["canonical_url"] == new_url
            assert listed[second.json()["association_id"]]["available"] is True
            restored = await client.post(
                "/repositories", json={"url": new_url, "branch": "main"}, headers=auth
            )
            assert restored.status_code == 202
            assert restored.json()["association_id"] == first_id
            assert restored.json()["available"] is True

    asyncio.run(check())


def test_fresh_checks_are_per_user_and_removal_is_independent(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_id = repository_id()
    name = f"Owner/Fresh-{repo_id}"
    url = f"https://github.com/{name}"
    outage = False
    requests = 0
    now = datetime(2026, 12, 11, tzinfo=UTC)
    monkeypatch.setattr(service, "utcnow", lambda: now)

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if outage:
            return httpx.Response(429)
        return (
            branch("main")
            if "/branches/" in request.url.path
            else metadata(repo_id, name)
        )

    async def check() -> None:
        nonlocal outage, now
        async with repository_api(handle) as client:
            alice, bob = await token(client), await token(client)
            first = await client.post("/repositories", json={"url": url}, headers=alice)
            assert first.status_code == 202 and requests == 2
            path = f"/repositories/{first.json()['association_id']}"
            outage = True
            now += timedelta(minutes=15) - timedelta(microseconds=1)
            refused = await client.post("/repositories", json={"url": url}, headers=bob)
            assert refused.status_code == 503 and refused.headers["Retry-After"]
            assert (await client.get("/repositories", headers=bob)).json() == []
            assert (
                await client.post("/repositories", json={"url": url}, headers=alice)
            ).status_code == 202
            now += timedelta(microseconds=1)
            assert (
                await client.post("/repositories", json={"url": url}, headers=alice)
            ).status_code == 503
            assert (await client.get("/repositories", headers=alice)).json()[0][
                "available"
            ] is False
            outage = False
            second = await client.post("/repositories", json={"url": url}, headers=bob)
            assert second.status_code == 202 and requests == 7
            assert second.json()["association_id"] != first.json()["association_id"]
            assert (await client.delete(path, headers=bob)).status_code == 404
            assert (await client.delete(path, headers=alice)).status_code == 204
            assert (await client.get("/repositories", headers=alice)).json() == []
            assert (await client.get("/repositories", headers=bob)).json()[0][
                "association_id"
            ] == second.json()["association_id"]

    asyncio.run(check())


@pytest.mark.parametrize("lost", ["repository", "branch"])
def test_confirmed_loss_blocks_an_earlier_positive_observation(
    migrated_database: str, lost: str
) -> None:
    repo_id = repository_id()
    name = f"Owner/Race-{repo_id}"
    url = f"https://github.com/{name}"
    delay_next = False
    missing = False
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal delay_next
        stage = "branch" if "/branches/" in request.url.path else "repository"
        if stage == lost and delay_next:
            delay_next = False
            waiting.set()
            await resume.wait()
        elif stage == lost and missing:
            return httpx.Response(404)
        return branch("main") if stage == "branch" else metadata(repo_id, name)

    async def check() -> None:
        nonlocal delay_next, missing
        async with repository_api(handle) as client:
            alice, bob = await token(client), await token(client)
            assert (
                await client.post("/repositories", json={"url": url}, headers=alice)
            ).status_code == 202
            delay_next = True
            async with asyncio.TaskGroup() as group:
                delayed = group.create_task(
                    client.post("/repositories", json={"url": url}, headers=bob)
                )
                async with asyncio.timeout(5):
                    await waiting.wait()
                missing = True
                denied = await client.post(
                    "/repositories", json={"url": url}, headers=alice
                )
                assert denied.status_code == 404
                assert (await client.get("/repositories", headers=alice)).json()[0][
                    "available"
                ] is False
                resume.set()
            assert delayed.result().status_code == 503
            assert (await client.get("/repositories", headers=bob)).json() == []
            missing = False
            restored = await client.post(
                "/repositories", json={"url": url}, headers=alice
            )
            assert restored.status_code == 202 and restored.json()["available"] is True

    asyncio.run(check())


def test_private_repository_is_unavailable(migrated_database: str) -> None:
    repo_id = repository_id()
    name = f"Owner/Private-{repo_id}"

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/repos/{name}"
        return httpx.Response(
            200, json={"id": repo_id, "private": True, "full_name": name}
        )

    async def check() -> None:
        async with repository_api(handle) as client:
            auth = await token(client)
            result = await client.post(
                "/repositories",
                json={"url": f"https://github.com/{name}"},
                headers=auth,
            )
            assert result.status_code == 404
            assert (await client.get("/repositories", headers=auth)).json() == []

    asyncio.run(check())
