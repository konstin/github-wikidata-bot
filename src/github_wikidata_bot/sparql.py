from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from collections import defaultdict
from email.utils import parsedate_to_datetime

import httpx2
import sentry_sdk

from github_wikidata_bot.project import WikidataProject
from github_wikidata_bot.settings import Settings, cache_root, sparql_dir
from github_wikidata_bot.wikidata_api import ServerError, WikidataClient

logger = logging.getLogger(__name__)


@sentry_sdk.trace
async def cached_sparql_query(
    query_name: str, use_cache: bool, wikidata: WikidataClient, settings: Settings
) -> list[dict[str, str]]:
    """Run a SPARQL query against wikidata, reading from a local cache if requested."""
    cache_path = cache_root().joinpath(f"{query_name}.json")
    if use_cache and cache_path.exists():
        return json.loads(cache_path.read_text())
    response = await run_sparql_query(query_name, wikidata, settings)
    cache_root().mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(response))
    return response


async def run_sparql_query(
    query_name: str, wikidata: WikidataClient, settings: Settings
) -> list[dict[str, str]]:
    query_text = sparql_dir().joinpath(f"{query_name}.rq").read_text()
    for attempt in range(settings.retries):
        try:
            return await wikidata.sparql_query(query_text)
        except (ServerError, httpx2.TransportError) as e:
            if attempt < settings.retries - 1:
                sleep = 2**attempt * 10
                if isinstance(e, ServerError) and e.retry_after:
                    sleep = _retry_after_seconds(e.retry_after, sleep)
                logger.warning(
                    f"SPARQL query {query_name} failed (attempt {attempt + 1}/{settings.retries}), retrying after {sleep}s: {str(e) or type(e).__name__}"
                )
                await asyncio.sleep(sleep)
                continue
            raise
    raise ValueError("retries can't be 0")


def _retry_after_seconds(value: str, fallback: int) -> float:
    """Retry-After can specify either a delay in seconds or an HTTP date."""
    try:
        if value.isdecimal():
            return int(value)
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        return max(0, when.timestamp() - time.time())
    except ValueError:
        return fallback


async def cached_projects_query(
    use_cache: bool,
    wikidata: WikidataClient,
    settings: Settings,
    project_filter: str | None,
) -> list[WikidataProject]:
    """Run a SPARQL query against wikidata, reading from a local cache if requested."""
    response = await cached_sparql_query(
        "free_software_items", use_cache, wikidata, settings
    )
    logger.info(f"SPARQL query found {len(response)} projects")

    invalid_repo = 0
    repo_filter = 0
    blacklist = 0
    inconsistent = 0
    duplicates = 0
    by_item: dict[str, list[WikidataProject]] = defaultdict(list)
    for project in response:
        try:
            project = WikidataProject.from_sparql(project)
        except ValueError as e:
            logger.debug(e)
            invalid_repo += 1
            continue

        if (
            project_filter
            and project_filter.lower() not in project.q_value_url.lower()
            and project_filter.lower() not in project.label.lower()
        ):
            repo_filter += 1
            continue
        if project.q_value in wikidata.denylist:
            logger.debug(f"{project.label} ({project.q_value}) is blacklisted")
            blacklist += 1
            continue

        by_item[project.q_value].append(project)

    # Rows are ordered by label, not item. Check all repositories for each item
    # before selecting one, even when a label is shared by several items.
    projects = []
    for rows in by_item.values():
        project = rows[0]
        if any(row.repo != project.repo for row in rows):
            logger.debug(f"Multiple GitHub repositories for {project.q_value_url}")
            inconsistent += len(rows)
            continue
        duplicates += len(rows) - 1
        projects.append(project)

    logger.info(
        f"{len(projects)} projects remain after filtering "
        + f"(invalid_repo: {invalid_repo}, repo_filter: {repo_filter}, blacklist: {blacklist}, "
        + f"duplicates: {duplicates}, inconsistent: {inconsistent})"
    )

    return projects


@sentry_sdk.trace
async def query_best_versions(
    use_cache: bool, wikidata: WikidataClient, settings: Settings
) -> dict[str, list[str]]:
    """Query for all software projects and their best version(s) on wikidata."""
    logger.info("Querying wikidata for project versions")
    response = await cached_sparql_query(
        "free_software_versions", use_cache, wikidata, settings
    )

    best_versions = defaultdict(list)
    for entry in response:
        best_versions[entry["project"]].append(entry["version"])
    best_versions = dict(best_versions)

    logger.info(
        f"Found {len(response)} best versions for {len(best_versions)} projects"
    )

    return best_versions
