# GitHub to Wikidata bot

Update Wikidata entries using metadata from GitHub.

For free software projects with a GitHub repository listed in Wikidata,
this script will perform the following steps,
using metadata collected from the GitHub API:

- Import all stable releases and the release dates, including release data, source, and a source title
- Update the project website
- Normalize the GitHub link

It is possible to [exclude items](https://www.wikidata.org/wiki/User:Github-wiki-bot/Exceptions) from being edited by the bot, and also to [allow using tags](https://www.wikidata.org/w/index.php?title=User:Github-wiki-bot/Whitelist) for projects without GitHub releases.

## Setup and usage

Install [uv][uv] and install the dependencies:

```shell
uv sync
```

[Generate a personal access token on GitHub][github-token] and a [bot password](https://www.wikidata.org/wiki/Special:BotPasswords). Create a `config.json` file with the GitHub token, your usename, the bot name and the bot password:

```json
{
  "username": "my-wikidata-username",
  "bot-name": "my-wikidata-bot",
  "password": "my-bot-password-32-chars-long",
  "github-oauth-token": "abcdedf1234567"
}
```

Run the bot in a terminal and enter the password for your bot account:

```shell
uv run main.py
```

Run `pytest`, `ruff format`, `ruff check` and `ty check` after making code changes:

```
uv run ruff format && uv run ruff check && uv run ty check && uv run pytest
```

## Why does the bot not work for item Q…?

- Does the entity already have a VCS repository set? Use [this query][no-repo-query]
  to determine entities without a repository.
- Does the entity list several distinct GitHub repositories? The bot skips these
  items to avoid mixing releases. A mirror on another host is fine. You can
  [list items with multiple repository URLs](src/sparql/free_software_items_with_multiple_repos.rq)
  for manual review.

## Statistics

You can find detailed statistics on [wmflabs][wmflabs].

[uv]: https://docs.astral.sh/uv/
[github-token]: https://help.github.com/articles/creating-a-personal-access-token-for-the-command-line/
[repo-property]: https://www.wikidata.org/wiki/Property:P1324
[no-repo-query]: https://github.com/konstin/github-wikidata-bot/blob/main/src/sparql/free_software_without_repository.rq
[wmflabs]: https://xtools.wmflabs.org/ec/wikidata/Github-wiki-bot
[logs]: https://gist.github.com/konstin/9b90ae895ad9a270102415474a56e613
