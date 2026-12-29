from __future__ import annotations

import datetime
from unittest.mock import AsyncMock

import pytest

from github_wikidata_bot.github import Project, Release
from github_wikidata_bot.project import GitHubRepo, WikidataProject
from github_wikidata_bot.run_summary import SkipReason
from github_wikidata_bot.settings import Settings
from github_wikidata_bot.wikidata_api import Claim, Item, MaxLagStats, WikidataClient
from github_wikidata_bot.wikidata_update import update_wikidata


@pytest.fixture
def project():
    repo = GitHubRepo("org", "project")
    now = datetime.datetime.now(datetime.UTC)
    return Project(
        wikidata=WikidataProject("Q1", "Project", repo),
        stable_release=[Release("1.0", now, f"{repo}/releases/tag/1.0", "release")],
        website=None,
        license=None,
        retrieved=now,
    )


@pytest.fixture
def wikidata():
    client = AsyncMock(spec=WikidataClient)
    client.edit_summary = "test"
    client.client = AsyncMock()
    client.get_entity.return_value = Item("Q1", {})
    return client


@pytest.mark.anyio
async def test_normalize_only_github_url(project, wikidata):
    mirror = Claim("P1324", "https://gitlab.com/org/project")
    github = Claim("P1324", "http://github.com/org/project.git")
    wikidata.get_entity.return_value.claims["P1324"] = [mirror, github]

    await update_wikidata(project, Settings(), wikidata, MaxLagStats())

    assert mirror == Claim("P1324", "https://gitlab.com/org/project")
    assert github.value == "https://github.com/org/project"
    assert "P8423" in github.qualifiers
    assert "P10627" in github.qualifiers
    saved = [call.args[1] for call in wikidata.save_claims.await_args_list]
    assert saved[0] == [github]
    assert saved[1][0].property == "P348"
    assert saved[1][0].value == "1.0"


@pytest.mark.anyio
async def test_duplicate_urls_allow_releases_without_merging_claims(project, wikidata):
    raw = Claim("P1324", "git://github.com/org/project.git")
    normalized = Claim("P1324", "https://github.com/org/project")
    wikidata.get_entity.return_value.claims["P1324"] = [raw, normalized]

    await update_wikidata(project, Settings(), wikidata, MaxLagStats())

    wikidata.remove_claim.assert_not_awaited()
    wikidata.save_claims.assert_awaited_once()
    assert wikidata.save_claims.await_args.args[1][0].property == "P348"


@pytest.mark.anyio
@pytest.mark.parametrize("repos", [["project", "other"], ["other"], []])
async def test_skip_changed_repos_since_query(project, wikidata, repos):
    wikidata.get_entity.return_value.claims["P1324"] = [
        Claim("P1324", f"https://github.com/org/{name}") for name in repos
    ]

    reason = await update_wikidata(project, Settings(), wikidata, MaxLagStats())

    wikidata.save_claims.assert_not_awaited()
    wikidata.add_claim.assert_not_awaited()
    assert reason is SkipReason.INVALID_PROJECT
