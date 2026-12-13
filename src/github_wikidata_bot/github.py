from __future__ import annotations

import asyncio
import datetime
import errno
import json
import logging
import os
import textwrap
import time
import zlib
from asyncio import Semaphore
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, TypedDict
from urllib.parse import quote_plus

import sentry_sdk
from httpx2 import (
    AsyncClient,
    HTTPError,
    HTTPStatusError,
    NetworkError,
    RemoteProtocolError,
    Response,
    TimeoutException,
)
from pydantic import BaseModel, TypeAdapter, ValidationError
from sentry_sdk import metrics

from github_wikidata_bot.project import GitHubRepo, WikidataProject
from github_wikidata_bot.run_summary import SkipReason
from github_wikidata_bot.settings import Secrets, Settings, cache_root
from github_wikidata_bot.version import SimpleSortableVersion, extract_version

logger = logging.getLogger(__name__)


class GitHubApi(Enum):
    """The APIs have separate rate limits."""

    REST = "rest"
    GRAPHQL = "graphql"


class RateLimitError(Exception):
    sleep: float
    api: GitHubApi

    def __init__(self, sleep: float, api: GitHubApi):
        self.sleep = sleep
        self.api = api


class GraphQLError(Exception):
    """GitHub GraphQL answered without usable data."""


# Use REST field names for the shared model.
GRAPHQL_RELEASE_FIELDS = """
    tag_name: tagName
    name
    prerelease: isPrerelease
    published_at: publishedAt
    html_url: url
"""
# Only the newest releases are fetched.
MAX_RELEASES_FETCHED = 1000


async def wait_for_rate_limit(seconds: float, api: GitHubApi) -> None:
    with sentry_sdk.start_span(
        op="github.rate_limit_wait", description=f"GitHub {api.value} rate-limit wait"
    ):
        start = time.perf_counter()
        try:
            await asyncio.sleep(seconds)
        finally:
            metrics.distribution(
                "bot.github.rate_limit_wait",
                time.perf_counter() - start,
                unit="second",
                attributes={"github.api": api.value},
            )


class RepositoryUnavailableError(HTTPStatusError):
    """GitHub reports that the repository is missing or access is blocked."""


@dataclass(frozen=True)
class RequestKey:
    url: str
    headers: frozenset[tuple[str, str]]


class RepositoryLicense(TypedDict):
    spdx_id: str | None


class RepositoryMetadata(TypedDict):
    name: str
    html_url: str
    homepage: str | None
    license: RepositoryLicense | None


REPOSITORY_METADATA_ADAPTER = TypeAdapter(RepositoryMetadata)


@dataclass(frozen=True)
class RepositorySummary:
    latest_releases: list[GitHubRelease]
    # Complete tag names from the requested repository, when available.
    tags: list[str] | None
    metadata: RepositoryMetadata | None = None
    release_fingerprint: ReleaseFingerprint | None = None


def _decode_json_response(response: Response) -> Any | None:
    """Decode a GitHub response, or return None for a 304 cache hit.

    The bot crashed while decoding a GitHub response that had passed the HTTP
    status check. If this happens again, log the status, headers, and first
    256 bytes of the body so we can see what GitHub sent. Re-raise the original
    error.
    """
    if response.status_code == 304:
        return None

    try:
        return response.json()
    except json.JSONDecodeError, UnicodeDecodeError:
        sensitive_headers = {
            "authorization",
            "proxy-authorization",
            "cookie",
            "set-cookie",
        }
        headers = [
            (name, "[redacted]" if name.lower() in sensitive_headers else value)
            for name, value in response.headers.multi_items()
        ]
        logger.warning(
            "GitHub response JSON decoding failed for %s (status=%d, headers=%r, "
            "body_bytes=%d, body_preview=%r)",
            response.url,
            response.status_code,
            headers,
            len(response.content),
            response.content[:256],
        )
        raise


class GitHubClient:
    auth_headers: dict[str, str]
    api_concurrency: Semaphore
    client: AsyncClient
    settings: Settings

    def __init__(self, secrets: Secrets, client: AsyncClient, settings: Settings):
        self.auth_headers = {"Authorization": f"token {secrets.github_oauth_token}"}
        self.api_concurrency = Semaphore(20)
        self.client = client
        self.settings = settings

    def auth_headers_for_url(self, url: str) -> dict[str, str]:
        prefix = "https://api.github.com/repos/"
        url = url.lower()
        if url.startswith(prefix):
            org = url[len(prefix) :].split("/", 1)[0]
            if org in self.settings.github_unauthenticated_orgs:
                return {}
        return self.auth_headers

    @sentry_sdk.trace
    async def fetch_json(
        self,
        url: str,
        caching_headers: dict[str, str] | None = None,
        *,
        query: str | None = None,
    ) -> tuple[Any | None, Mapping[str, str], str]:
        """Fetch REST JSON or a GraphQL query with retries and rate-limit handling.

        Returns `(payload, headers, response_url)`. `payload` is `None` if the
        server returned 304 Not Modified.
        """
        response = await self._fetch_response(url, caching_headers, query=query)
        payload = _decode_json_response(response)
        return payload, response.headers, str(response.url)

    async def _fetch_response(
        self,
        url: str,
        caching_headers: dict[str, str] | None = None,
        *,
        query: str | None = None,
    ) -> Response:
        if caching_headers is None:
            caching_headers = {}
        api = GitHubApi.REST if query is None else GitHubApi.GRAPHQL

        for attempt in range(self.settings.retries):
            try:
                if query is None:
                    response = await self.client.get(
                        url,
                        headers={**self.auth_headers_for_url(url), **caching_headers},
                    )
                else:
                    response = await self.client.post(
                        url, headers=self.auth_headers, json={"query": query}
                    )
                    # We've seen repeated GraphQL decoding failures on queries that
                    # succeeded on replay. GitHub can return HTTP 200 with no body,
                    # so treat that specific failure as transient.
                    if response.status_code == 200 and not response.content:
                        raise RemoteProtocolError(
                            "Empty GitHub GraphQL response (HTTP 200, request ID: "
                            f"{response.headers.get('x-github-request-id')})",
                            request=response.request,
                        )
            except (NetworkError, RemoteProtocolError, TimeoutException) as err:
                if attempt == self.settings.retries - 1:
                    raise
                backoff = 2**attempt
                logger.warning(
                    f"GitHub {type(err).__name__} for {url}, "
                    f"retrying after {backoff}s: {err}"
                )
                await asyncio.sleep(backoff)
                continue
            if (
                500 <= response.status_code < 600
                and attempt < self.settings.retries - 1
            ):
                backoff = 2**attempt
                logger.warning(
                    f"GitHub {response.status_code} for {url}, "
                    f"retrying after {backoff}s"
                )
                await asyncio.sleep(backoff)
                continue
            break
        else:
            raise ValueError("retries can't be 0")

        if response.status_code == 451:
            raise RepositoryUnavailableError(
                f"GitHub repository unavailable (HTTP 451): {response.url}",
                request=response.request,
                response=response,
            )

        # We stop before we hit the actual rate limit cause github doesn't seem to like it
        # if we go to zero.
        total_limit = int(response.headers.get("x-ratelimit-limit", "0"))
        remaining_requests = int(response.headers.get("x-ratelimit-remaining", "0"))
        if "x-ratelimit-reset" in response.headers and (
            remaining_requests < total_limit * 0.1
            or (response.status_code == 403 and remaining_requests == 0)
        ):
            reset = response.headers["x-ratelimit-reset"]
            seconds_to_reset = int(reset) - time.time()
            # Sleep a second longer as buffer
            for key, value in response.headers.items():
                if key.startswith("x-ratelimit"):
                    logger.info(f"header {key}: {value}")
            raise RateLimitError(seconds_to_reset + 1, api)

        if response.status_code == 429:
            # We've hit github's abuse limits, wait 5min and try again
            raise RateLimitError(5 * 60, api)

        if response.status_code == 304:
            logger.info(f"Not modified: {url}")
        else:
            response.raise_for_status()
            if caching_headers:
                logger.info(f"Fresh response: {response.url}")
            else:
                logger.info(f"Fetched: {response.url}")

        return response

    async def fetch_repository_summaries_graphql(
        self, repos: list[GitHubRepo]
    ) -> dict[GitHubRepo, RepositorySummary]:
        """Fetch repository metadata, release previews, and selective full tag lists."""
        # GraphQL requires authentication, so query these organizations through REST only.
        repos = list(
            dict.fromkeys(
                repo
                for repo in repos
                if repo.org.lower() not in self.settings.github_unauthenticated_orgs
            )
        )
        if not repos:
            return {}
        if len(repos) > 100:
            raise ValueError("Repository batches must contain at most 100 repositories")

        # Use REST field names for the shared model and include prereleases.
        release_and_tag_preview = f"""
            name
            html_url: url
            homepage: homepageUrl
            license: licenseInfo {{ spdx_id: spdxId }}
            refs(refPrefix: "refs/tags/", first: 1) {{
                nodes {{ name }}
                pageInfo {{ hasNextPage }}
            }}
            releases(first: 1, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
                totalCount
                nodes {{ {GRAPHQL_RELEASE_FIELDS} }}
            }}
        """
        repositories = await self._fetch_graphql_repositories(
            repos, release_and_tag_preview
        )
        summaries = {}
        repos_needing_tags = []
        for repo, repository in repositories.items():
            nodes = repository["releases"]["nodes"]
            # The list and its single requested node are both nullable.
            if nodes is None or nodes == [None]:
                continue
            releases = RELEASE_LIST_ADAPTER.validate_python(nodes)
            fingerprint = ReleaseFingerprint(
                count=repository["releases"]["totalCount"],
                latest=releases[0] if releases else None,
            )
            tags = None
            metadata = None
            same_repo = repository.get("nameWithOwner") == f"{repo.org}/{repo.project}"
            if same_repo:
                try:
                    metadata = REPOSITORY_METADATA_ADAPTER.validate_python(repository)
                except ValidationError:
                    pass  # Incomplete metadata falls back to the REST lookup.

            # The fast path only uses tags for release-free repositories at the requested name.
            if not releases and same_repo:
                refs = repository.get("refs") or {}
                if (refs.get("pageInfo") or {}).get("hasNextPage") is True:
                    repos_needing_tags.append(repo)
                else:
                    tags = _complete_graphql_tags(refs)
            summaries[repo] = RepositorySummary(releases, tags, metadata, fingerprint)

        if repos_needing_tags:
            tag_page = """
                refs(refPrefix: "refs/tags/", first: 100) {
                    nodes { name }
                    pageInfo { hasNextPage }
                }
            """
            repositories = await self._fetch_graphql_repositories(
                repos_needing_tags, tag_page
            )
            for repo, repository in repositories.items():
                if repository.get("nameWithOwner") != f"{repo.org}/{repo.project}":
                    continue
                tags = _complete_graphql_tags(repository.get("refs") or {})
                if tags is not None:
                    summaries[repo] = replace(summaries[repo], tags=tags)

        return summaries

    async def _fetch_graphql_repositories(
        self, repos: list[GitHubRepo], fields: str
    ) -> dict[GitHubRepo, dict[str, Any]]:
        repo_by_alias = {f"repo{idx}": repo for idx, repo in enumerate(repos)}
        selection = "\n".join(
            f"""
            {alias}: repository(owner: {json.dumps(repo.org)}, name: {json.dumps(repo.project)}) {{
                nameWithOwner
                {fields}
            }}
            """
            for alias, repo in repo_by_alias.items()
        )
        query = f"query {{ {selection} rateLimit {{ cost }} }}"
        for attempt in range(self.settings.retries):
            try:
                payload, headers, _ = await self.fetch_json(
                    "https://api.github.com/graphql", query=query
                )
                assert isinstance(payload, dict)
                errors = payload.get("errors", [])
                if any(error.get("type") == "RATE_LIMITED" for error in errors):
                    raise RateLimitError(
                        float(headers.get("retry-after", 300)), GitHubApi.GRAPHQL
                    )
            except RateLimitError as err:
                if attempt == self.settings.retries - 1:
                    logger.warning(
                        "GitHub GraphQL rate limit retries exhausted; using REST"
                    )
                    return {}
                logger.info(
                    f"GitHub GraphQL rate limit, sleeping for {int(err.sleep)}s"
                )
                await wait_for_rate_limit(err.sleep, GitHubApi.GRAPHQL)
                continue
            except HTTPError as err:
                logger.warning(
                    f"GitHub GraphQL repository lookup failed; using REST: {err}"
                )
                return {}
            break
        else:
            raise ValueError("retries can't be 0")

        for error in errors:
            logger.warning(f"GitHub GraphQL repository lookup: {error['message']}")
            path = error.get("path")
            if not path:
                return {}
            repo_by_alias.pop(path[0], None)

        data = payload.get("data") or {}
        repositories_by_repo = {
            repo: data[alias]
            for alias, repo in repo_by_alias.items()
            if data.get(alias) is not None
        }
        cost = (data.get("rateLimit") or {}).get("cost")
        logger.info(
            f"Fetched GraphQL data for {len(repositories_by_repo)}/{len(repos)} repositories "
            f"(cost: {cost})"
        )
        return repositories_by_repo

    async def fetch_releases_graphql(
        self, repo: GitHubRepo
    ) -> tuple[ReleaseFingerprint, list[GitHubRelease]]:
        """Fetch the newest releases without their assets, and their fingerprint.

        Asset download counts change the REST etags all the time, and assets make
        the REST pages too large for some repositories.
        """
        fingerprint: ReleaseFingerprint | None = None
        releases: list[GitHubRelease] = []
        cursor = None
        while True:
            after = f", after: {json.dumps(cursor)}" if cursor else ""
            query = f"""query {{
                repository(owner: {json.dumps(repo.org)}, name: {json.dumps(repo.project)}) {{
                    releases(first: 100{after}, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
                        total_count: totalCount
                        page_info: pageInfo {{
                            has_next_page: hasNextPage
                            end_cursor: endCursor
                        }}
                        nodes {{ {GRAPHQL_RELEASE_FIELDS} tag {{ id }} }}
                    }}
                }}
            }}"""
            payload, headers, _ = await self.fetch_json(
                "https://api.github.com/graphql", query=query
            )
            assert isinstance(payload, dict)  # For the type checker
            if errors := payload.get("errors"):
                if any(error.get("type") == "RATE_LIMITED" for error in errors):
                    raise RateLimitError(
                        float(headers.get("retry-after", 300)), GitHubApi.GRAPHQL
                    )
                raise GraphQLError(", ".join(error["message"] for error in errors))
            repository = (payload.get("data") or {}).get("repository") or {}
            try:
                page = GraphQLReleasePage.model_validate(repository.get("releases"))
            except ValidationError as err:
                # The repository, the list and its nodes are nullable.
                raise GraphQLError(f"Incomplete releases for {repo}") from err

            if fingerprint is None:
                fingerprint = ReleaseFingerprint(
                    count=page.total_count,
                    latest=page.nodes[0].release() if page.nodes else None,
                )
            for node in page.nodes:
                # REST doesn't list releases whose tag was deleted.
                if node.tag is not None:
                    releases.append(node.release())
            if (
                not page.page_info.has_next_page
                or len(releases) >= MAX_RELEASES_FETCHED
            ):
                break
            cursor = page.page_info.end_cursor

        assert fingerprint is not None  # For the type checker
        logger.info(f"Fetched {len(releases)} releases through GraphQL for {repo}")
        return fingerprint, releases[:MAX_RELEASES_FETCHED]


def _complete_graphql_tags(refs: dict[str, Any]) -> list[str] | None:
    if (refs.get("pageInfo") or {}).get("hasNextPage") is not False:
        return None
    nodes = refs.get("nodes")
    if not isinstance(nodes, list) or not all(
        isinstance(node, dict) and isinstance(node.get("name"), str) for node in nodes
    ):
        return None
    # Match the order of the REST tag list.
    return sorted(node["name"] for node in nodes)


class CachedGitHubClient(GitHubClient):
    """Reuse successful GET responses for one repository group."""

    def __init__(self, client: GitHubClient):
        self.auth_headers = client.auth_headers
        self.api_concurrency = client.api_concurrency
        self.client = client.client
        self.settings = client.settings
        self._responses: dict[RequestKey, Response] = {}

    @sentry_sdk.trace
    async def fetch_json(
        self,
        url: str,
        caching_headers: dict[str, str] | None = None,
        *,
        query: str | None = None,
    ) -> tuple[Any | None, Mapping[str, str], str]:
        if query is not None:
            return await super().fetch_json(url, caching_headers, query=query)

        if caching_headers is None:
            caching_headers = {}
        cache_key = RequestKey(url, frozenset(caching_headers.items()))
        if (response := self._responses.get(cache_key)) is None:
            response = await self._fetch_response(url, caching_headers)
        else:
            logger.info(f"Reusing response: {url}")

        # Decode on each use so callers cannot mutate another item's payload.
        payload = _decode_json_response(response)
        self._responses[cache_key] = response
        return payload, response.headers, str(response.url)


@dataclass
class Release:
    version: str
    timestamp: datetime.datetime
    page: str
    release_type: str


@dataclass
class ReleaseTag:
    version: str
    page: str
    release_type: str
    tag_url: str
    tag_type: str
    sha: str


@dataclass
class Project:
    wikidata: WikidataProject
    stable_release: list[Release]
    website: str | None
    license: str | None
    retrieved: datetime.datetime
    # The repo from the response url, to track renames (through redirects).
    canonical_repo: GitHubRepo | None = None
    no_stable_release_reason: SkipReason | None = None


async def fetch_cached(
    api_url: str, cache_path: Path, client: GitHubClient, allow_stale: bool
) -> tuple[Any, str]:
    """Fetch JSON with caching. Returns `(payload, response_url)`."""
    cache_path.parent.mkdir(exist_ok=True, parents=True)
    if (cached := _read_cached_response(cache_path, CachedResponse)) is not None:
        if allow_stale:
            logger.info(f"Assumed fresh: {api_url}")
            return cached.payload, cached.metadata.response_url or api_url

        logger.info(f"Revalidating: {api_url}")
        headers = {"If-None-Match": cached.metadata.etag}
        payload, headers, response_url = await client.fetch_json(api_url, headers)
        if payload is None:
            logger.info(f"Revalidated, not modified: {api_url}")
            return cached.payload, response_url
    else:
        logger.info(f"No cache: {api_url}")
        headers = {}
        payload, headers, response_url = await client.fetch_json(api_url, headers)
        assert payload is not None  # For the type checker

    etag = headers["etag"]
    if etag.startswith("W/"):
        # Bad etag parsing
        etag = etag.removeprefix("W/")
    cached_release: CachedResponse = CachedResponse(
        metadata=CacheMeta(etag=etag, response_url=response_url), payload=payload
    )
    _write_cached_response(cache_path, cached_release)
    return payload, response_url


class CacheMeta(BaseModel):
    etag: str
    # The final URL after redirects, if different from the request URL.
    response_url: str | None = None


class CachedResponse(BaseModel):
    metadata: CacheMeta
    payload: Any


class GitHubRelease(BaseModel):
    """The fields needed to analyse a GitHub release."""

    tag_name: str | None = None
    name: str | None = None
    prerelease: bool
    published_at: str | None
    html_url: str


RELEASE_LIST_ADAPTER = TypeAdapter(list[GitHubRelease])


class CachedReleasePage(CachedResponse):
    payload: list[GitHubRelease]


class GraphQLTag(BaseModel):
    id: str


class GraphQLRelease(GitHubRelease):
    # Null if the tag was deleted.
    tag: GraphQLTag | None

    def release(self) -> GitHubRelease:
        return GitHubRelease(**self.model_dump(exclude={"tag"}))


class GraphQLPageInfo(BaseModel):
    has_next_page: bool
    end_cursor: str | None


class GraphQLReleasePage(BaseModel):
    total_count: int
    page_info: GraphQLPageInfo
    nodes: list[GraphQLRelease]


class ReleaseFingerprint(BaseModel):
    """Changes when a release is added or removed, or the latest release is edited."""

    count: int
    latest: GitHubRelease | None


class CachedReleases(BaseModel):
    fingerprint: ReleaseFingerprint
    fetched: datetime.datetime
    releases: list[GitHubRelease]


def _read_cached_response[Cache: BaseModel](
    cache_path: Path, cache_type: type[Cache]
) -> Cache | None:
    try:
        return cache_type.model_validate_json(cache_path.read_bytes())
    except FileNotFoundError:
        return None
    except ValidationError as err:
        logger.warning(f"Ignoring invalid GitHub cache: {cache_path}")
        # Report corruption even though a fresh fetch lets the bot recover.
        sentry_sdk.capture_exception(err)
        return None


def _open_unnamed_cache_file(cache_dir: Path) -> int | None:
    if not hasattr(os, "O_TMPFILE") or not Path("/proc/self/fd").is_dir():
        return None
    # The unnamed inode is discarded when its last fd closes, even after SIGKILL.
    # O_EXCL is omitted so we can link the completed file into the cache.
    try:
        return os.open(cache_dir, os.O_TMPFILE | os.O_WRONLY, 0o600)
    except OSError as err:
        if err.errno not in {errno.EINVAL, errno.EISDIR, errno.EOPNOTSUPP}:
            raise
        return None


def _write_cached_response(cache_path: Path, cached: BaseModel) -> None:
    """Publish the cache only after the complete response has been written."""
    fd = _open_unnamed_cache_file(cache_path.parent)
    if fd is None:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cache_path.parent, delete_on_close=False
        ) as cache_file:
            cache_file.write(cached.model_dump_json())
            cache_file.close()
            Path(cache_file.name).replace(cache_path)
        return

    with os.fdopen(fd, "w", encoding="utf-8") as cache_file:
        cache_file.write(cached.model_dump_json())
        # Flush Python's buffer before making the file visible to readers.
        cache_file.flush()
        # Hard links cannot replace an existing path. Remove the old cache only
        # after staging is complete; the brief gap is a safe, refetchable miss.
        cache_path.unlink(missing_ok=True)
        try:
            # Dereference the procfs fd symlink to link the completed inode,
            # rather than the symlink itself, directly to the final cache path.
            os.link(
                f"/proc/self/fd/{cache_file.fileno()}",
                cache_path,
                follow_symlinks=True,
            )
        except FileExistsError:
            # Another writer has already published a complete response.
            pass


@sentry_sdk.trace
async def get_releases(
    repo: GitHubRepo,
    repo_cache_root: Path,
    client: GitHubClient,
    allow_stale: bool,
    fingerprint: ReleaseFingerprint | None = None,
) -> list[GitHubRelease]:
    """Fetch releases through GraphQL, or through REST without a fingerprint."""
    if fingerprint is not None:
        try:
            return await _get_releases_graphql(
                repo, repo_cache_root, client, allow_stale, fingerprint
            )
        except (GraphQLError, HTTPError) as err:
            logger.warning(
                f"GitHub GraphQL release lookup for {repo} failed; using REST: {err}"
            )
    return await _get_releases_rest(repo, repo_cache_root, client, allow_stale)


def _release_cache_max_age(repo: GitHubRepo) -> datetime.timedelta:
    """The fingerprint misses edits to older releases, so refresh every one to two weeks.

    The age depends on the repository to spread the refreshes over the runs.
    """
    return datetime.timedelta(days=7 + zlib.crc32(str(repo).encode()) % 7)


async def _get_releases_graphql(
    repo: GitHubRepo,
    repo_cache_root: Path,
    client: GitHubClient,
    allow_stale: bool,
    fingerprint: ReleaseFingerprint,
) -> list[GitHubRelease]:
    """Fetch releases through GraphQL, unless the cache matches the fingerprint."""
    cache_path = repo_cache_root.joinpath("releases.json")
    now = datetime.datetime.now(datetime.UTC)
    cached = _read_cached_response(cache_path, CachedReleases)
    if cached is not None and allow_stale:
        logger.info(f"Cache unchecked: releases of {repo}")
        return cached.releases
    if (
        cached is not None
        and cached.fingerprint == fingerprint
        and now - cached.fetched < _release_cache_max_age(repo)
    ):
        logger.info(f"Releases unchanged: {repo}")
        return cached.releases

    # The releases may be newer than the fingerprint from the start of the batch.
    fingerprint, releases = await client.fetch_releases_graphql(repo)
    repo_cache_root.mkdir(exist_ok=True, parents=True)
    _write_cached_response(
        cache_path,
        CachedReleases(fingerprint=fingerprint, fetched=now, releases=releases),
    )
    return releases


async def _get_releases_rest(
    repo: GitHubRepo, repo_cache_root: Path, client: GitHubClient, allow_stale: bool
) -> list[GitHubRelease]:
    """Fetch releases, reducing the page size if GitHub cannot serve larger pages."""
    try:
        return await _get_releases(repo, repo_cache_root, client, allow_stale, 100)
    except (HTTPStatusError, RemoteProtocolError) as err:
        if isinstance(err, HTTPStatusError) and err.response.status_code != 504:
            raise
        logger.warning(
            f"GitHub release requests for {repo} failed after retries: {err}; "
            "restarting with 30 releases per page"
        )

    # Page offsets change with the page size, so restart with a separate cache.
    return await _get_releases(repo, repo_cache_root, client, allow_stale, 30)


async def _get_releases(
    repo: GitHubRepo,
    repo_cache_root: Path,
    client: GitHubClient,
    allow_stale: bool,
    per_page: int,
) -> list[GitHubRelease]:
    releases_cache = repo_cache_root.joinpath(f"releases-{per_page}")
    releases_cache.mkdir(exist_ok=True, parents=True)

    # Preserve the 1000-release limit even when the page size does not divide it.
    max_releases = MAX_RELEASES_FETCHED
    max_pages = (max_releases + per_page - 1) // per_page
    all_releases: list[GitHubRelease] = []
    for page_number in range(1, max_pages + 1):
        page_url = f"{repo.api_releases()}?page={page_number}&per_page={per_page}"
        page_cache = releases_cache.joinpath(f"{page_number}.json")
        if (cached := _read_cached_response(page_cache, CachedReleasePage)) is not None:
            if allow_stale:
                logger.info(f"Cache unchecked: {page_url}")
                all_releases += cached.payload
                # A short page marks the end of the release history.
                if len(cached.payload) < per_page:
                    break
                else:
                    continue

            logger.info(f"Revalidating: {page_url}")
            headers = {"If-None-Match": cached.metadata.etag}
            page_releases, headers, _url = await client.fetch_json(page_url, headers)
            # If the first page matches, assume all other pages are fresh too.
            # Older releases rarely change, so this can save a lot of requests.
            if page_releases is None:
                all_releases += cached.payload
                if page_number == 1:
                    allow_stale = True
                # A short page marks the end of the release history.
                if len(cached.payload) < per_page:
                    break
                else:
                    continue
        else:
            logger.info(f"No cache: {page_url}")
            headers = {}
            page_releases, headers, _url = await client.fetch_json(page_url, headers)
            assert page_releases is not None  # For the type checker

        logger.info(f"Fresh response: {page_url}")

        etag = headers["etag"]
        if etag.startswith("W/"):
            # Bad etag parsing
            etag = etag.removeprefix("W/")
        cached_release = CachedReleasePage(
            metadata=CacheMeta(etag=etag), payload=page_releases
        )
        _write_cached_response(page_cache, cached_release)
        all_releases += cached_release.payload

        # A short page marks the end of the release history.
        if len(cached_release.payload) < per_page:
            break

    return all_releases[:max_releases]


def analyse_release(release: GitHubRelease, project_name: str | None) -> Release | None:
    """
    Heuristics to find the version number and according metadata for a release
    marked with github's release-feature
    """
    match_tag_name = extract_version(release.tag_name or "", project_name)
    match_name = extract_version(release.name or "", project_name)
    if (
        match_tag_name is not None
        and match_name is not None
        and match_tag_name != match_name
    ):
        logger.debug(
            f"Conflicting versions {match_tag_name} and {match_name} "
            f"for tag {release.tag_name} and name {release.name} in {project_name}"
        )
        return None
    elif match_tag_name is not None:
        release_type, version = match_tag_name
        original_version = release.tag_name
    elif match_name is not None:
        release_type, version = match_name
        original_version = release.name
    else:
        return None

    # Often prereleases aren't marked as such, so we need manually catch those cases
    if not release.prerelease and release_type != "stable":
        logger.debug(f"Diverting release type: {original_version}")
        release_type = "unstable"
    elif release.prerelease and release_type == "stable":
        release_type = "unstable"

    if release.published_at is None:
        raise TypeError("GitHub release has no published_at timestamp")
    timestamp = datetime.datetime.fromisoformat(release.published_at)

    return Release(
        version=version,
        timestamp=timestamp,
        page=release.html_url,
        release_type=release_type,
    )


def analyse_tag(
    release: dict, project_info: Mapping[str, Any], invalid_version_strings: list[str]
) -> ReleaseTag | None:
    """
    Heuristics to find the version number and according meta-data for a release
    not marked with github's release-feature but tagged with git.

    Compared to analyse_release this needs an extra API-call which makes this
    function considerably slower.
    """
    project_name = project_info["name"]
    tag_name = release.get("ref", "refs/tags/")[10:]
    match_name = extract_version(tag_name, project_name)
    if match_name is not None:
        release_type, version = match_name
    else:
        invalid_version_strings.append(tag_name)
        return None

    tag_type = release["object"]["type"]
    tag_url = release["object"]["url"]
    sha = release["object"]["sha"]
    html_url = project_info["html_url"] + "/releases/tag/" + quote_plus(tag_name)

    return ReleaseTag(
        version=version,
        page=html_url,
        release_type=release_type,
        tag_type=tag_type,
        tag_url=tag_url,
        sha=sha,
    )


async def get_date_from_tag_details(
    release: ReleaseTag, tag_details: dict[str, Any]
) -> Release | None:
    if release.tag_type == "tag":
        # For some weird reason the api might not always have a date
        if not tag_details["tagger"]["date"]:
            logger.info(f"No tag date for {release.tag_url}")
            return None
        timestamp = tag_details["tagger"]["date"]
        date = datetime.datetime.fromisoformat(timestamp)
    elif release.tag_type == "commit":
        if not tag_details["committer"]["date"]:
            logger.info(f"No tag date for {release.tag_url}")
            return None
        timestamp = tag_details["committer"]["date"]
        date = datetime.datetime.fromisoformat(timestamp)
    else:
        raise NotImplementedError(f"Unknown type of tag: {release.tag_type}")

    return Release(
        version=release.version,
        release_type=release.release_type,
        timestamp=date,
        page=release.page,
    )


@sentry_sdk.trace
async def get_data_from_github(
    project: WikidataProject,
    allow_stale: bool,
    client: GitHubClient,
    settings: Settings,
    # This is data from wikidata
    tags_over_releases: list[str],
    no_tags: bool,
    metadata: RepositoryMetadata | None = None,
    release_fingerprint: ReleaseFingerprint | None = None,
) -> Project:
    """
    Retrieve the following data from github:
     - website / homepage
     - version number string and release date of all stable releases

    Version marked with github's own release-function are received primarily.
    Only if a project has none releases marked that way this function will fall
    back to parsing the tags of the project.

    All data is preprocessed, i.e. the version numbers are extracted and
    unmarked prereleases are discovered
    """
    # For the sources of the wikidata claims.
    retrieved = datetime.datetime.now(datetime.UTC)

    repo_cache_root = (
        cache_root().joinpath(project.repo.org).joinpath(project.repo.project)
    )

    canonical_repo = None
    if metadata is None:
        api_url = project.repo.api_base()
        try:
            project_info, response_url = await fetch_cached(
                api_url, repo_cache_root.joinpath("index.json"), client, allow_stale
            )
        except HTTPStatusError as err:
            if err.response.status_code == 404:
                raise RepositoryUnavailableError(
                    str(err), request=err.request, response=err.response
                ) from err
            raise

        # GitHub redirects renamed repositories to an API URL containing their numeric ID.
        if response_url != api_url:
            canonical_repo = GitHubRepo(
                project_info["owner"]["login"], project_info["name"]
            )
            logger.info(f"Repo renamed: {project.repo} -> {canonical_repo}")
    else:
        project_info = metadata

    website = project_info.get("homepage")
    if project_license := project_info.get("license"):
        spdx_id = project_license["spdx_id"]
    else:
        spdx_id = None

    releases = await get_releases(
        project.repo, repo_cache_root, client, allow_stale, release_fingerprint
    )

    invalid_releases = []
    extracted: list[Release | None] = []
    only_prereleases = True
    for release in releases:
        result = analyse_release(release, project_info["name"])
        if result:
            extracted.append(result)
        else:
            invalid_releases.append((release.tag_name, release.name))
        if not release.prerelease and (
            result is None or result.release_type == "stable"
        ):
            only_prereleases = False

    if invalid_releases:
        message = ", ".join(str(i) for i in invalid_releases)
        message = textwrap.shorten(message, width=200, placeholder="...")
        logger.info(f"{len(invalid_releases)} invalid releases: {message}")

    tags = [] if no_tags else None
    if settings.read_tags and (
        len(extracted) == 0 or project.q_value in tags_over_releases
    ):
        logger.info("Falling back to tags")
        tags = []
        if not no_tags:
            try:
                cache_file = repo_cache_root.joinpath("tags-index").joinpath(
                    "index.json"
                )
                tags, _tags_url = await fetch_cached(
                    project.repo.api_tags(), cache_file, client, allow_stale
                )
            except HTTPStatusError as e:
                # GitHub raises 404 if there are no tags, 409 for empty repos
                if e.response.status_code not in (404, 409):
                    raise

        invalid_version_strings: list[str] = []
        extracted_tags = [
            analyse_tag(release, project_info, invalid_version_strings)
            for release in tags
        ]
        only_prereleases = only_prereleases and all(
            tag is not None and tag.release_type != "stable" for tag in extracted_tags
        )
        filtered = [v for v in extracted_tags if v is not None]
        filtered.sort(key=lambda x: SimpleSortableVersion(x.version))
        if len(filtered) > settings.max_tags:
            logger.info(
                f"Limiting {project.q_value} to {settings.max_tags} of {len(filtered)} tags "
                f"for performance reasons."
            )
            filtered = filtered[-settings.max_tags :]

        # Fetch tags in parallel
        # TODO: Don't use the API, use the git interface instead?
        async def tag_with_limit(tag: ReleaseTag) -> Release | None:
            async with client.api_concurrency:
                cache_file = repo_cache_root.joinpath("tags-detail").joinpath(
                    f"{tag.sha}.json"
                )
                # Assumption: Tags are immutable, the page never needs to be refreshed.
                tag_details, _tag_url = await fetch_cached(
                    tag.tag_url, cache_file, client, True
                )
                return await get_date_from_tag_details(tag, tag_details)

        extracted = list(
            await asyncio.gather(*[tag_with_limit(tag) for tag in filtered])
        )
        if invalid_version_strings:
            message = ", ".join(invalid_version_strings)
            message = textwrap.shorten(message, width=200, placeholder="...")
            logger.info(f"Invalid version strings in tags of {project.repo}: {message}")

    stable_release = []
    for extract in extracted:
        if extract and extract.release_type == "stable":
            stable_release.append(extract)

    no_stable_release_reason = None
    if not stable_release:
        if (releases or tags) and only_prereleases:
            no_stable_release_reason = SkipReason.PRERELEASES_ONLY
        elif not releases and tags == []:
            no_stable_release_reason = SkipReason.NO_RELEASES_OR_TAGS
        else:
            no_stable_release_reason = SkipReason.NO_USABLE_STABLE_RELEASE

    return Project(
        wikidata=project,
        stable_release=stable_release,
        website=website,
        license=spdx_id,
        retrieved=retrieved,
        canonical_repo=canonical_repo,
        no_stable_release_reason=no_stable_release_reason,
    )
