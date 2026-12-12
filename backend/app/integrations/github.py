import asyncio
import re
from dataclasses import dataclass
from urllib.parse import quote, urljoin

import httpx

API = "https://api.github.com"
OWNER = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?"
NAME = r"[a-zA-Z0-9_.-]{1,100}"
REPOSITORY_URL = re.compile(
    rf"(?i:https://github\.com)/({OWNER})/([a-zA-Z0-9_.-]{{1,104}})/?"
)
METADATA_URL = re.compile(
    rf"{re.escape(API)}/(?:repos/{OWNER}/{NAME}|repositories/[0-9]{{1,19}})"
)
PAGE_SIZE = 30
MAX_REDIRECTS = 3


class GitHubUnavailable(Exception):
    pass


class GitHubNotFound(Exception):
    pass


@dataclass(frozen=True)
class RepositoryName:
    owner: str
    name: str

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return self.url.lower()

    @property
    def api_url(self) -> str:
        return f"{API}/repos/{self.owner}/{self.name}"


def parse_repository_url(url: str) -> RepositoryName:
    match = REPOSITORY_URL.fullmatch(url)
    if not match:
        raise ValueError("Expected an HTTPS GitHub repository URL")
    owner, name = match.groups()
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not 0 < len(name) <= 100 or name in {".", ".."}:
        raise ValueError("Expected an HTTPS GitHub repository URL")
    return RepositoryName(owner, name)


def validate_branch(branch: str) -> str:
    if (
        not isinstance(branch, str)
        or not branch
        or len(branch.encode()) > 1024
        or branch.startswith("-")
        or branch == "@"
        or branch.endswith(".")
        or ".." in branch
        or "@{" in branch
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch)
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in branch.split("/")
        )
    ):
        raise ValueError("Invalid Git branch name")
    return branch


@dataclass(frozen=True)
class PublicRepository:
    github_id: int
    name: RepositoryName
    default_branch: str
    size_kib: int | None = None

    @property
    def branches_url(self) -> str:
        return f"{API}/repositories/{self.github_id}/branches"


class GitHubClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def metadata(self, name: RepositoryName) -> PublicRepository:
        response = await self._get(name.api_url, metadata=True)
        try:
            data = response.json()
            private = data["private"]
            visibility = data.get("visibility", "public")
            if private is True or visibility in {"private", "internal"}:
                raise GitHubNotFound
            github_id = data["id"]
            if (
                private is not False
                or visibility != "public"
                or type(github_id) is not int
                or not 0 < github_id < 2**63
            ):
                raise ValueError
            canonical = parse_repository_url(f"https://github.com/{data['full_name']}")
            size = data.get("size")
            if size is not None and (type(size) is not int or size < 0):
                raise ValueError
            return PublicRepository(
                github_id, canonical, validate_branch(data["default_branch"]), size
            )
        except (ValueError, TypeError, KeyError) as error:
            raise GitHubUnavailable from error

    async def branches(
        self, repo: PublicRepository, page: int
    ) -> tuple[list[str], int | None]:
        response = await self._get(
            repo.branches_url,
            params={"page": page, "per_page": PAGE_SIZE},
        )
        try:
            data = response.json()
            if not isinstance(data, list) or len(data) > PAGE_SIZE:
                raise ValueError
            branches = [validate_branch(branch["name"]) for branch in data]
            # Use the relation as a signal without following its URL.
            return branches, page + 1 if "next" in response.links else None
        except (ValueError, TypeError, KeyError) as error:
            raise GitHubUnavailable from error

    async def branch_sha(self, repo: PublicRepository, branch: str) -> str:
        response = await self._get(f"{repo.branches_url}/{quote(branch, safe='')}")
        try:
            data = response.json()
            sha = data["commit"]["sha"]
            if data["name"] != branch or not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
                raise ValueError
            return sha.lower()
        except (ValueError, TypeError, KeyError) as error:
            raise GitHubUnavailable from error

    async def _get(
        self, url: str, *, metadata: bool = False, params: dict[str, int] | None = None
    ) -> httpx.Response:
        try:
            async with asyncio.timeout(10):
                for redirects in range(MAX_REDIRECTS + 1):
                    response = await self.client.get(
                        url, params=params, follow_redirects=False
                    )
                    if response.status_code in (404, 410, 451):
                        raise GitHubNotFound
                    if response.status_code == 200:
                        return response
                    if (
                        not metadata
                        or not response.has_redirect_location
                        or redirects == MAX_REDIRECTS
                    ):
                        break
                    url = urljoin(url, response.headers["location"])
                    if not METADATA_URL.fullmatch(url) or url.rsplit("/", 1)[-1] in {
                        ".",
                        "..",
                    }:
                        break
        except (TimeoutError, ValueError, httpx.HTTPError) as error:
            raise GitHubUnavailable from error
        raise GitHubUnavailable
