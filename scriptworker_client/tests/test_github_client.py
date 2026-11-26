import base64
import hashlib
import json
from pathlib import Path
from string import Template
from textwrap import dedent

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import taskcluster.aio
from aioresponses import CallbackResult
from gql.transport.exceptions import TransportQueryError
from graphql import strip_ignored_characters
from aiohttp import ClientResponseError
from simple_github.client import GITHUB_API_ENDPOINT, GITHUB_GRAPHQL_ENDPOINT
from taskcluster.exceptions import TaskclusterRestFailure
from yarl import URL

from scriptworker_client.github_client import GithubClient, UnknownBranchError


@pytest.mark.asyncio
async def test_create_branch(aioresponses, github_client):
    branch_name = "new-feature"
    from_branch = "main"
    repo_id = "R_abc123"
    source_oid = "def456"

    # First query gets repo ID and source OID
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={"data": {"repository": {"id": repo_id, "object": {"oid": source_oid}}}},
    )
    # Second query creates the branch
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={"data": {"createRef": {"ref": {"name": f"refs/heads/{branch_name}"}}}},
    )

    await github_client.create_branch(branch_name=branch_name, from_branch=from_branch)

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    info_request = aioresponses.requests[key][-2][1]["json"]
    create_request = aioresponses.requests[key][-1][1]["json"]

    assert info_request == {
        "query": dedent(
            f"""
            query getRepoInfo {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                id
                object(expression: "{from_branch}") {{
                  oid
                }}
              }}
            }}"""
        ).strip(),
    }
    assert create_request == {
        "query": dedent(
            """
            mutation ($input: CreateRefInput!) {
              createRef(input: $input) {
                ref {
                  name
                }
              }
            }"""
        ).strip(),
        "variables": {
            "input": {
                "repositoryId": repo_id,
                "name": f"refs/heads/{branch_name}",
                "oid": source_oid,
            }
        },
    }


@pytest.mark.asyncio
async def test_create_branch_dry_run(aioresponses, github_client):
    branch_name = "new-feature"
    from_branch = "main"
    repo_id = "R_abc123"
    source_oid = "def456"

    # Only the info query should be made in dry_run mode
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={"data": {"repository": {"id": repo_id, "object": {"oid": source_oid}}}},
    )

    await github_client.create_branch(branch_name=branch_name, from_branch=from_branch, dry_run=True)

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    # Only one request should be made (the info query, not the mutation)
    assert len(aioresponses.requests[key]) == 1


@pytest.mark.asyncio
async def test_create_branch_unknown_source_branch(aioresponses, github_client):
    branch_name = "new-feature"
    from_branch = "nonexistent"

    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={"data": {"repository": {"id": "R_abc123", "object": None}}},
    )

    with pytest.raises(UnknownBranchError, match=f"branch '{from_branch}' not found in repo!"):
        await github_client.create_branch(branch_name=branch_name, from_branch=from_branch)


@pytest.mark.asyncio
async def test_commit(aioresponses, github_client):
    branch = "main"
    message = "Commit it!"
    additions = {"version.txt": "foobar"}
    deletions = [
        "README.md",
    ]
    head_oid = "123"

    # First query is to get the oid of last commit
    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {"object": {"oid": head_oid}}}})
    # Second query is to commit
    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {}})

    await github_client.commit(branch, message, additions, deletions)

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    called_with = aioresponses.requests[key][-1][1]["json"]

    expected_additions = [{"path": k, "contents": base64.b64encode(v.encode("utf-8")).decode("utf-8")} for k, v in additions.items()]
    expected_deletions = [{"path": d} for d in deletions]
    assert called_with == {
        "query": dedent(
            """
            mutation ($input: CreateCommitOnBranchInput!) {
              createCommitOnBranch(input: $input) {
                commit {
                  url
                }
              }
            }
            """
        ).strip(),
        "variables": {
            "input": {
                "branch": {"branchName": branch, "repositoryNameWithOwner": f"{github_client.owner}/{github_client.repo}"},
                "expectedHeadOid": head_oid,
                "fileChanges": {"additions": expected_additions, "deletions": expected_deletions},
                "message": {"headline": message},
            }
        },
    }


@pytest.mark.asyncio
async def test_commit_retry(aioresponses, github_client):
    head_oid = "123"
    branch = "main"
    message = "Commit it!"
    additions = {"version.txt": "foobar"}
    expected_attempts = 3

    counter = 0

    def callback(url, **kwargs):
        nonlocal counter
        counter += 1
        if counter % 2 == 1:
            return CallbackResult(status=200, payload={"data": {"repository": {"object": {"oid": head_oid}}}})
        return CallbackResult(
            status=200,
            payload={
                "errors": [
                    {
                        "type": "NOT_FOUND",
                        "path": ["createCommitOnBranch"],
                        "locations": [{"line": 2, "column": 3}],
                        "message": f"No commit exists with specified expectedHeadOid '{head_oid}'.",
                    }
                ]
            },
        )

    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, callback=callback, repeat=True)

    with pytest.raises(TransportQueryError):
        await github_client.commit(branch, message, additions)

    assert counter == expected_attempts * 2  # two queries per attempt


@pytest.mark.asyncio
async def test_get_files(aioresponses, github_client):
    branch = "main"
    expected = {"README.md": "Hello!", "version.txt": "109.1.0"}
    aliases = {
        "README.md": "a" + hashlib.md5("README.md".encode()).hexdigest(),
        "version.txt": "a" + hashlib.md5("version.txt".encode()).hexdigest(),
    }
    files = list(expected)

    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {aliases[k]: {"text": v} for k, v in expected.items()}}})

    result = await github_client.get_files(files, branch)
    assert result == expected

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    called_with = aioresponses.requests[key][-1][1]["json"]

    files = list(map(Path, files))
    assert called_with == {
        "query": dedent(
            f"""
            query getFileContents {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                {aliases[str(files[0])]}: object(expression: "{branch}:{files[0]}") {{
                  ... on Blob {{
                    text
                  }}
                }}
                {aliases[str(files[1])]}: object(expression: "{branch}:{files[1]}") {{
                  ... on Blob {{
                    text
                  }}
                }}
              }}
            }}
            """
        ).strip(),
    }


@pytest.mark.asyncio
async def test_get_files_multiple_requests(aioresponses, github_client):
    branch = "main"
    expected = {"README.md": "Hello!", "version.txt": "109.1.0"}
    aliases = {
        "README.md": "a" + hashlib.md5("README.md".encode()).hexdigest(),
        "version.txt": "a" + hashlib.md5("version.txt".encode()).hexdigest(),
    }
    files = list(expected)

    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {aliases["README.md"]: {"text": expected["README.md"]}}}})
    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {aliases["version.txt"]: {"text": expected["version.txt"]}}}})

    result = await github_client.get_files(files, branch, files_per_request=1)
    assert result == expected

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    first_request = aioresponses.requests[key][-2][1]["json"]
    second_request = aioresponses.requests[key][-1][1]["json"]

    files = [Path(file) for file in files]
    assert first_request == {
        "query": dedent(
            f"""
            query getFileContents {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                {aliases["README.md"]}: object(expression: "{branch}:README.md") {{
                  ... on Blob {{
                    text
                  }}
                }}
              }}
            }}
            """
        ).strip(),
    }
    assert second_request == {
        "query": dedent(
            f"""
            query getFileContents {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                {aliases["version.txt"]}: object(expression: "{branch}:version.txt") {{
                  ... on Blob {{
                    text
                  }}
                }}
              }}
            }}
            """
        ).strip(),
    }


@pytest.mark.asyncio
async def test_get_files_with_missing(aioresponses, github_client):
    branch = "main"
    files = ["README.md", "version.txt", "missing.txt"]
    expected = {"README.md": "Hello!", "version.txt": "109.1.0", "missing.txt": None}
    aliases = {
        "README.md": "a" + hashlib.md5("README.md".encode()).hexdigest(),
        "version.txt": "a" + hashlib.md5("version.txt".encode()).hexdigest(),
        "missing.txt": "a" + hashlib.md5("missing.txt".encode()).hexdigest(),
    }

    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={"data": {"repository": {aliases["README.md"]: {"text": "Hello!"}, aliases["version.txt"]: {"text": "109.1.0"}, aliases["missing.txt"]: None}}},
    )

    result = await github_client.get_files(files, branch)
    assert result == expected

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    called_with = aioresponses.requests[key][-1][1]["json"]

    files = list(map(Path, files))
    assert called_with == {
        "query": dedent(
            f"""
            query getFileContents {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                {aliases[str(files[0])]}: object(expression: "{branch}:{files[0]}") {{
                  ... on Blob {{
                    text
                  }}
                }}
                {aliases[str(files[1])]}: object(expression: "{branch}:{files[1]}") {{
                  ... on Blob {{
                    text
                  }}
                }}
                {aliases[str(files[2])]}: object(expression: "{branch}:{files[2]}") {{
                  ... on Blob {{
                    text
                  }}
                }}
              }}
            }}
            """
        ).strip(),
    }


@pytest.mark.asyncio
async def test_get_branch_head_oid(aioresponses, github_client):
    branch = "main"
    head_oid = "123"

    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {"object": {"oid": head_oid}}}})

    result = await github_client.get_branch_head_oid(branch)
    assert result == head_oid

    aioresponses.assert_called()
    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    called_with = aioresponses.requests[key][-1][1]["json"]

    assert called_with == {
        "query": dedent(
            f"""
            query getLatestCommit {{
              repository(owner: "{github_client.owner}", name: "{github_client.repo}") {{
                object(expression: "{branch}") {{
                  oid
                }}
              }}
            }}
            """
        ).strip(),
    }


@pytest.mark.asyncio
async def test_get_branch_head_oid_branch_not_found(aioresponses, github_client):
    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {"ref": None}}})

    with pytest.raises(UnknownBranchError, match="branch 'branchy' not found in repo!"):
        await github_client.get_branch_head_oid("branchy")


@pytest.mark.asyncio
async def test_get_repository_files(aioresponses, github_client):
    branch = "main"
    expected = [
        "file1",
        "file2",
        "a/b/bfile1",
        "a/b/c/d/e/deepfile1",
    ]

    # we expect more than one request because of the deeply nested file
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {
                                "name": "file1",
                                "type": "blob",
                                "object": {},
                            },
                            {
                                "name": "file2",
                                "type": "blob",
                                "object": {},
                            },
                            {
                                "name": "a",
                                "type": "tree",
                                "object": {
                                    "entries": [
                                        {
                                            "name": "b",
                                            "type": "tree",
                                            "object": {
                                                "entries": [
                                                    {
                                                        "name": "bfile1",
                                                        "type": "blob",
                                                        "object": {},
                                                    },
                                                    {
                                                        "name": "c",
                                                        "type": "tree",
                                                        "object": {
                                                            "entries": [
                                                                {
                                                                    "name": "d",
                                                                    "type": "tree",
                                                                }
                                                            ]
                                                        },
                                                    },
                                                ],
                                            },
                                        },
                                    ]
                                },
                            },
                        ]
                    }
                }
            }
        },
    )
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {"entries": [{"name": "e", "type": "tree", "object": {"entries": [{"name": "deepfile1", "type": "blob", "object": {}}]}}]}
                }
            }
        },
    )

    result = await github_client.get_file_listing(branch=branch, depth_per_query=4)
    assert result == expected

    aioresponses.assert_called()

    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    first_request = aioresponses.requests[key][-2][1]["json"]
    second_request = aioresponses.requests[key][-1][1]["json"]

    first_request["query"] = strip_ignored_characters(first_request["query"])
    assert first_request == {
        "query": Template(
            strip_ignored_characters(
                f"""
            query RepoFiles {{
              repository(owner: "$owner", name: "$repo") {{
                path0: object(expression: "main:") {{
                  ... on Tree {{
                    entries {{
                      name
                      type
                      object {{
                        ... on Tree {{
                          entries {{
                            name
                            type
                            object {{
                              ... on Tree {{
                                entries {{
                                  name
                                  type
                                  object {{
                                    ... on Tree {{
                                      entries {{
                                        name
                                        type
                                      }}
                                    }}
                                  }}
                                }}
                              }}
                            }}
                          }}
                        }}
                      }}
                    }}
                  }}
                }}
              }}
            }}
            """
            ),
        ).substitute(owner=github_client.owner, repo=github_client.repo)
    }
    second_request["query"] = strip_ignored_characters(second_request["query"])
    assert second_request == {
        "query": Template(
            strip_ignored_characters(
                f"""
            query RepoFiles {{
              repository(owner: "$owner", name: "$repo") {{
                path0: object(expression: "main:a/b/c/d") {{
                  ... on Tree {{
                    entries {{
                      name
                      type
                      object {{
                        ... on Tree {{
                          entries {{
                            name
                            type
                            object {{
                              ... on Tree {{
                                entries {{
                                  name
                                  type
                                  object {{
                                    ... on Tree {{
                                      entries {{
                                        name
                                        type
                                      }}
                                    }}
                                  }}
                                }}
                              }}
                            }}
                          }}
                        }}
                      }}
                    }}
                  }}
                }}
              }}
            }}
            """
            ),
        ).substitute(owner=github_client.owner, repo=github_client.repo)
    }


@pytest.mark.asyncio
async def test_get_file_listing_paths_per_query_inheritance(aioresponses, github_client):
    """Test that paths_per_query parameter is properly inherited in recursive calls."""
    branch = "main"
    paths = ["dir1", "dir2", "dir3", "dir4", "dir5"]  # More than paths_per_query=2, so we need to split

    # First call: processes first 2 paths (dir1, dir2)
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {
                                "name": "file1.txt",
                                "type": "blob",
                            }
                        ]
                    },
                    "path1": {
                        "entries": [
                            {
                                "name": "file2.txt",
                                "type": "blob",
                            }
                        ]
                    },
                }
            }
        },
    )
    # Second call: processes excess paths with paths_per_query=2 (dir3, dir4)
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {
                                "name": "file3.txt",
                                "type": "blob",
                            }
                        ]
                    },
                    "path1": {
                        "entries": [
                            {
                                "name": "file4.txt",
                                "type": "blob",
                            }
                        ]
                    },
                }
            }
        },
    )
    # Third call: processes remaining excess path (dir5) with paths_per_query=2
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {
                                "name": "file5.txt",
                                "type": "blob",
                            }
                        ]
                    }
                }
            }
        },
    )

    result = await github_client.get_file_listing(paths=paths, branch=branch, paths_per_query=2)

    expected = ["dir1/file1.txt", "dir2/file2.txt", "dir3/file3.txt", "dir4/file4.txt", "dir5/file5.txt"]
    assert sorted(result) == sorted(expected)

    # Verify all 3 requests were made (this demonstrates paths_per_query is inherited)
    assert len(aioresponses.requests[("POST", URL(GITHUB_GRAPHQL_ENDPOINT))]) == 3


@pytest.mark.asyncio
async def test_get_repository_files_with_initial_subtree(aioresponses, github_client):
    branch = "main"
    expected = [
        "a/b/c/d/e/deepfile1",
    ]

    # we expect more than one request because of the deeply nested file
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {
                                "name": "d",
                                "type": "tree",
                                "object": {
                                    "entries": [
                                        {
                                            "name": "e",
                                            "type": "tree",
                                        },
                                    ]
                                },
                            },
                        ]
                    }
                }
            }
        },
    )
    aioresponses.post(
        GITHUB_GRAPHQL_ENDPOINT,
        status=200,
        payload={
            "data": {
                "repository": {
                    "path0": {
                        "entries": [
                            {"name": "deepfile1", "type": "blob", "object": {}},
                        ]
                    }
                }
            }
        },
    )

    result = await github_client.get_file_listing("a/b/c", branch=branch, depth_per_query=2)
    assert result == expected

    aioresponses.assert_called()

    key = ("POST", URL(GITHUB_GRAPHQL_ENDPOINT))
    first_request = aioresponses.requests[key][-2][1]["json"]
    second_request = aioresponses.requests[key][-1][1]["json"]

    first_request["query"] = strip_ignored_characters(first_request["query"])

    assert first_request == {
        "query": Template(
            strip_ignored_characters(
                f"""
            query RepoFiles {{
              repository(owner: "$owner", name: "$repo") {{
                path0: object(expression: "main:a/b/c") {{
                  ... on Tree {{
                    entries {{
                      name
                      type
                      object {{
                        ... on Tree {{
                          entries {{
                            name
                            type
                          }}
                        }}
                      }}
                    }}
                  }}
                }}
              }}
            }}
            """
            ),
        ).substitute(owner=github_client.owner, repo=github_client.repo)
    }

    second_request["query"] = strip_ignored_characters(second_request["query"])
    assert second_request == {
        "query": Template(
            strip_ignored_characters(
                f"""
            query RepoFiles {{
              repository(owner: "$owner", name: "$repo") {{
                path0: object(expression: "main:a/b/c/d/e") {{
                  ... on Tree {{
                    entries {{
                      name
                      type
                      object {{
                        ... on Tree {{
                          entries {{
                            name
                            type
                          }}
                        }}
                      }}
                    }}
                  }}
                }}
              }}
            }}
            """
            ),
        ).substitute(owner=github_client.owner, repo=github_client.repo)
    }


TASKCLUSTER_OPTIONS = {"rootUrl": "https://taskcluster.example.com", "credentials": {"clientId": "worker-client", "accessToken": "worker-access-token"}}


def _mock_taskcluster_auth(monkeypatch, **kwargs):
    client = MagicMock(githubRepoToken=AsyncMock(**kwargs))
    auth_constructor = MagicMock(return_value=client)
    monkeypatch.setattr(taskcluster.aio, "Auth", auth_constructor)
    return auth_constructor, client


def _expires_in(**kwargs):
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).isoformat()


def _mock_head_oid(aioresponses, oid="abc"):
    aioresponses.post(GITHUB_GRAPHQL_ENDPOINT, status=200, payload={"data": {"repository": {"object": {"oid": oid}}}})


def _authorization_headers(aioresponses):
    return [request.kwargs["headers"]["Authorization"] for request in aioresponses.requests[("POST", URL(GITHUB_GRAPHQL_ENDPOINT))]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "app, permissions",
    [
        ("write", {"contents": "write"}),
        ("issue", {"issues": "write", "pull_requests": "read"}),
    ],
)
async def test_taskcluster_app_auth(aioresponses, monkeypatch, caplog, app, permissions):
    auth_constructor, tc_client = _mock_taskcluster_auth(monkeypatch, return_value={"token": "installation-token", "expires": _expires_in(hours=1)})

    async with GithubClient("Some_Owner", "Some_Repo", app, permissions, TASKCLUSTER_OPTIONS) as client:
        # Tokens are requested lazily.
        tc_client.githubRepoToken.assert_not_awaited()
        _mock_head_oid(aioresponses)
        assert await client.get_branch_head_oid("main") == "abc"

    auth_constructor.assert_called_once_with(TASKCLUSTER_OPTIONS)
    tc_client.githubRepoToken.assert_awaited_once_with(app, "some_owner", {"repositories": ["some_repo"], "permissions": permissions})
    assert _authorization_headers(aioresponses) == ["Bearer installation-token"]
    assert "installation-token" not in caplog.text


@pytest.mark.asyncio
async def test_taskcluster_app_auth_reuses_token(aioresponses, monkeypatch):
    _, tc_client = _mock_taskcluster_auth(monkeypatch, return_value={"token": "installation-token", "expires": _expires_in(hours=1)})

    async with GithubClient("owner", "repo", "write", {"contents": "write"}, TASKCLUSTER_OPTIONS) as client:
        for _ in range(2):
            _mock_head_oid(aioresponses)
            await client.get_branch_head_oid("main")

    tc_client.githubRepoToken.assert_awaited_once()


@pytest.mark.asyncio
async def test_taskcluster_app_auth_refreshes_expiring_token(aioresponses, monkeypatch):
    _, tc_client = _mock_taskcluster_auth(
        monkeypatch,
        side_effect=[
            {"token": "first-token", "expires": _expires_in(minutes=1)},
            {"token": "second-token", "expires": _expires_in(hours=1)},
        ],
    )

    async with GithubClient("owner", "repo", "write", {"contents": "write"}, TASKCLUSTER_OPTIONS) as client:
        for _ in range(2):
            _mock_head_oid(aioresponses)
            await client.get_branch_head_oid("main")

    assert tc_client.githubRepoToken.await_count == 2
    assert _authorization_headers(aioresponses) == ["Bearer first-token", "Bearer second-token"]


@pytest.mark.asyncio
async def test_taskcluster_app_auth_permission_failure(monkeypatch):
    _, tc_client = _mock_taskcluster_auth(monkeypatch, side_effect=TaskclusterRestFailure("forbidden", None, status_code=403))
    async with GithubClient("owner", "repo", "write", {"contents": "write"}, TASKCLUSTER_OPTIONS) as client:
        with pytest.raises(TaskclusterRestFailure):
            await client.get_branch_head_oid("main")
    tc_client.githubRepoToken.assert_awaited_once()


def test_taskcluster_app_auth_empty_permissions(monkeypatch):
    _mock_taskcluster_auth(monkeypatch)
    with pytest.raises(ValueError, match="'permissions' must not be empty"):
        GithubClient("owner", "repo", "write", {}, TASKCLUSTER_OPTIONS)


@pytest.mark.asyncio
async def test_taskcluster_app_auth_from_config(aioresponses, monkeypatch):
    auth_constructor, tc_client = _mock_taskcluster_auth(monkeypatch, return_value={"token": "installation-token", "expires": _expires_in(hours=1)})
    config = {"github_app": "write", "github_app_permissions": {"contents": "write"}, "taskcluster_options": TASKCLUSTER_OPTIONS}

    async with GithubClient.from_config(config, "owner", "repo") as client:
        _mock_head_oid(aioresponses)
        await client.get_branch_head_oid("main")

    auth_constructor.assert_called_once_with(TASKCLUSTER_OPTIONS)
    tc_client.githubRepoToken.assert_awaited_once_with("write", "owner", {"repositories": ["repo"], "permissions": {"contents": "write"}})
    assert _authorization_headers(aioresponses) == ["Bearer installation-token"]


@pytest.mark.asyncio
async def test_static_token_auth(aioresponses, monkeypatch, caplog):
    auth_constructor, _ = _mock_taskcluster_auth(monkeypatch)

    async with GithubClient.from_config({"token": "static-token"}, "owner", "repo") as client:
        _mock_head_oid(aioresponses)
        await client.get_branch_head_oid("main")

    auth_constructor.assert_not_called()
    assert _authorization_headers(aioresponses) == ["Bearer static-token"]
    assert "static-token" not in caplog.text


REPO_API = f"{GITHUB_API_ENDPOINT}/repos/mozilla-mobile/placeholder-repo"
UPLOAD_URL = "https://uploads.github.com/repos/mozilla-mobile/placeholder-repo/releases/1/assets"


def _rest_requests(aioresponses, method, url):
    return aioresponses.requests.get((method, URL(url)), [])


@pytest.mark.asyncio
async def test_get_release_by_tag(aioresponses, github_client):
    aioresponses.get(f"{REPO_API}/releases/tags/v1.0", status=200, payload={"id": 1, "tag_name": "v1.0"})
    assert await github_client.get_release_by_tag("v1.0") == {"id": 1, "tag_name": "v1.0"}


@pytest.mark.asyncio
async def test_get_release_by_tag_not_found(aioresponses, github_client):
    aioresponses.get(f"{REPO_API}/releases/tags/v1.0", status=404, payload={"message": "Not Found"})
    assert await github_client.get_release_by_tag("v1.0") is None


@pytest.mark.asyncio
async def test_get_release_by_tag_error(aioresponses, github_client):
    aioresponses.get(f"{REPO_API}/releases/tags/v1.0", status=403, payload={"message": "Forbidden"})
    with pytest.raises(ClientResponseError):
        await github_client.get_release_by_tag("v1.0")


@pytest.mark.asyncio
async def test_create_issue_comment(aioresponses, github_client):
    url = f"{REPO_API}/issues/42/comments"
    aioresponses.post(url, status=201, payload={"id": 7})
    assert await github_client.create_issue_comment(42, "Hello") == {"id": 7}
    (request,) = _rest_requests(aioresponses, "POST", url)
    assert json.loads(request.kwargs["data"]) == {"body": "Hello"}


@pytest.mark.asyncio
async def test_create_release(aioresponses, github_client):
    aioresponses.post(f"{REPO_API}/releases", status=201, payload={"id": 1})
    assert await github_client.create_release(tag_name="v1.0", name="Release 1.0", prerelease=False) == {"id": 1}
    (request,) = _rest_requests(aioresponses, "POST", f"{REPO_API}/releases")
    assert json.loads(request.kwargs["data"]) == {"tag_name": "v1.0", "name": "Release 1.0", "prerelease": False}


@pytest.mark.asyncio
async def test_update_release(aioresponses, github_client):
    aioresponses.patch(f"{REPO_API}/releases/1", status=200, payload={"id": 1, "name": "New name"})
    assert await github_client.update_release(1, name="New name") == {"id": 1, "name": "New name"}
    (request,) = _rest_requests(aioresponses, "PATCH", f"{REPO_API}/releases/1")
    assert json.loads(request.kwargs["data"]) == {"name": "New name"}


@pytest.mark.asyncio
async def test_get_release_assets(aioresponses, github_client):
    aioresponses.get(f"{REPO_API}/releases/1/assets?page=1&per_page=2", status=200, payload=[{"id": 1}, {"id": 2}])
    aioresponses.get(f"{REPO_API}/releases/1/assets?page=2&per_page=2", status=200, payload=[{"id": 3}])
    assert await github_client.get_release_assets(1, per_page=2) == [{"id": 1}, {"id": 2}, {"id": 3}]


@pytest.mark.asyncio
async def test_delete_release_asset(aioresponses, github_client):
    aioresponses.delete(f"{REPO_API}/releases/assets/10", status=204)
    assert await github_client.delete_release_asset(10) is None
    assert len(_rest_requests(aioresponses, "DELETE", f"{REPO_API}/releases/assets/10")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type, expected_content_type", (("application/zip", "application/zip"), (None, "application/octet-stream")))
async def test_upload_release_asset(aioresponses, github_client, tmp_path, content_type, expected_content_type):
    path = tmp_path / "target.zip"
    path.write_bytes(b"some data")
    release = {"id": 1, "upload_url": f"{UPLOAD_URL}{{?name,label}}"}
    aioresponses.post(f"{UPLOAD_URL}?name=target.zip", status=201, payload={"id": 100, "name": "target.zip"})

    assert await github_client.upload_release_asset(release, "target.zip", path, content_type) == {"id": 100, "name": "target.zip"}

    (request,) = _rest_requests(aioresponses, "POST", f"{UPLOAD_URL}?name=target.zip")
    assert request.kwargs["headers"]["Authorization"] == "Bearer 111"
    assert request.kwargs["headers"]["Content-Type"] == expected_content_type
    assert request.kwargs["data"].name == str(path)


@pytest.mark.asyncio
async def test_upload_release_asset_error(aioresponses, github_client, tmp_path):
    path = tmp_path / "target.zip"
    path.write_bytes(b"some data")
    aioresponses.post(f"{UPLOAD_URL}?name=target.zip", status=422, payload={"message": "already_exists"})
    with pytest.raises(ClientResponseError):
        await github_client.upload_release_asset({"upload_url": f"{UPLOAD_URL}{{?name,label}}"}, "target.zip", path)


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", ["héllo", b"\xff\x00"])
@pytest.mark.parametrize(
    "message, expected", [("Headline", {"headline": "Headline"}), ("Headline\n\nBody\nMore", {"headline": "Headline", "body": "\nBody\nMore"})]
)
async def test_commit_bytes_and_message(monkeypatch, contents, message, expected):
    underlying = AsyncMock()
    monkeypatch.setattr("scriptworker_client.github_client.TokenClient", MagicMock(return_value=underlying))
    async with GithubClient.from_config({"token": "token"}, "owner", "repo") as client:
        monkeypatch.setattr(client, "get_branch_head_oid", AsyncMock(return_value="head"))
        await client.commit("main", message, {"file": contents}, ["old"])
    variables = underlying.execute.call_args.kwargs["variables"]["input"]
    data = contents.encode("utf-8") if isinstance(contents, str) else contents
    assert variables["fileChanges"] == {"additions": [{"path": "file", "contents": base64.b64encode(data).decode("ascii")}], "deletions": [{"path": "old"}]}
    assert variables["message"] == expected
    assert variables["expectedHeadOid"] == "head"
