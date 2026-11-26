"""Treescript git functions."""

import base64
import hashlib
import json
import logging
from collections import defaultdict
from pathlib import Path
from string import Template
from textwrap import dedent
from typing import Any, Dict, List, Optional, Tuple, Union

import aiohttp
from gql.transport.exceptions import TransportQueryError
from simple_github import AppClient, AsyncClient, TaskclusterAuth, TokenClient

from scriptworker_client.utils import retry_async

log = logging.getLogger(__name__)


class UnknownBranchError(Exception):
    pass


class EmptyPathError(Exception):
    pass


class GithubClient:
    def __init__(
        self,
        owner: str,
        repo: str,
        app: str,
        permissions: Dict[str, str],
        taskcluster_options: Dict[str, Any],
    ):
        """Create a client for ``owner``/``repo``, authenticated as ``app``.

        Tokens are repository scoped GitHub App installation tokens issued by
        Taskcluster's ``auth.githubRepoToken``. The Taskcluster credentials
        need an
        ``auth:github-repo-token:<app>/<owner>/<repo>:<permission>:<level>``
        scope for each requested permission. Use the worker's credentials
        rather than the task's, so that only the worker can obtain tokens.

        Args:
            owner (str): The repository owner.
            repo (str): The repository name.
            app (str): The name of the GitHub App, as registered in Taskcluster.
            permissions (dict): GitHub permission names mapped to access
                levels, e.g. ``{"contents": "write"}``.
            taskcluster_options (dict): Options for the ``taskcluster`` client
                used to request tokens, containing ``rootUrl`` and
                ``credentials``.
        """
        self.owner = owner
        self.repo = repo
        auth = TaskclusterAuth(
            app,
            owner,
            repo,
            permissions,
            taskcluster_options=taskcluster_options,
        )
        self._client = AsyncClient(auth=auth)

    @classmethod
    def from_config(cls, github_config: Dict[str, Any], owner: str, repo: str):
        """Create a client for ``owner``/``repo`` from worker configuration.

        ``github_config`` contains one of:

        * ``github_app``, ``github_app_permissions`` and
          ``taskcluster_options``: passed to the main constructor.
        * ``app_id`` and ``privkey_file``: authenticate as a GitHub App
          installation directly. Deprecated.
        * ``token``: a static GitHub token. Deprecated.

        Args:
            github_config (dict): The authentication configuration.
            owner (str): The repository owner.
            repo (str): The repository name.
        """
        if app := github_config.get("github_app"):
            return cls(
                owner,
                repo,
                app,
                github_config["github_app_permissions"],
                github_config["taskcluster_options"],
            )

        if github_config.get("token"):
            client = TokenClient(github_config["token"])
        else:
            with open(github_config["privkey_file"]) as fh:
                privkey = fh.read()
            client = AppClient(
                github_config["app_id"], privkey, owner=owner, repositories=[repo]
            )

        self = cls.__new__(cls)
        self.owner = owner
        self.repo = repo
        self._client = client
        return self

    async def close(self):
        await self._client.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *excinfo):
        await self.close()

    async def create_branch(
        self, branch_name: str, from_branch: Optional[str] = None, dry_run: bool = False
    ) -> None:
        """Create a new branch in the repository.

        Args:
            branch_name (str): The name of the new branch to create.
            from_branch (str): The branch to create the new branch from. Uses the
                repository's default branch if unspecified (optional).
            dry_run (bool): If it's a dry run
        """
        # Get the repository ID and source OID in one query
        source_branch = from_branch or "HEAD"
        info_query = Template(dedent("""
            query getRepoInfo {
              repository(owner: "$owner", name: "$repo") {
                id
                object(expression: "$branch") {
                  oid
                }
              }
            }"""))
        str_info_query = info_query.substitute(
            owner=self.owner, repo=self.repo, branch=source_branch
        )
        repo = (await self._client.execute(str_info_query))["repository"]

        if repo.get("object") is None:
            raise UnknownBranchError(f"branch '{source_branch}' not found in repo!")

        repo_id = repo["id"]
        source_oid = repo["object"]["oid"]

        create_branch_mutation = dedent("""
            mutation ($input: CreateRefInput!) {
              createRef(input: $input) {
                ref {
                  name
                }
              }
            }""")
        variables = {
            "input": {
                "repositoryId": repo_id,
                "name": f"refs/heads/{branch_name}",
                "oid": source_oid,
            }
        }

        verb = "Would create" if dry_run else "Creating"
        log.debug(
            f"{verb} {branch_name} on repo {self.repo}[{repo_id}] at {source_branch}@{source_oid}"
        )
        if not dry_run:
            await self._client.execute(create_branch_mutation, variables=variables)

    async def commit(
        self,
        branch: str,
        message: str,
        additions: Optional[Dict[str, Union[str, bytes]]] = None,
        deletions: Optional[List[str]] = None,
    ) -> None:
        """Commit changes to the given repository and branch.

        Args:
            branch (str): The branch name to commit to.
            message (str): The commit message to use.
            additions (Dict): Files to add or update in the commit. Of the form
                `{<path>: <contents>}` (optional).
            deletions (List): Files to delete in the commit. Of the form
                `[<path>]` (optional).
        """
        changes = defaultdict(list)
        if additions:
            for name, contents in additions.items():
                data = contents.encode("utf-8") if isinstance(contents, str) else contents
                changes["additions"].append(
                    {
                        "path": name,
                        "contents": base64.b64encode(data).decode("ascii"),
                    }
                )

        if deletions:
            changes["deletions"] = [{"path": p} for p in deletions]

        if not changes:
            log.warn("No changes to commit, aborting.")
            return

        commit_query = """
            mutation ($input: CreateCommitOnBranchInput!) {
              createCommitOnBranch(input: $input)  {
                commit { url }
              }
            }
        """
        headline, separator, body = message.partition("\n")
        commit_message = {"headline": headline}
        if separator:
            commit_message["body"] = body
        variables = {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": f"{self.owner}/{self.repo}",
                    "branchName": branch,
                },
                "message": commit_message,
                "fileChanges": changes,
                "expectedHeadOid": None,
            }
        }

        # Retry the query a few times in-case the head_oid was changed.
        async def _execute():
            head_oid = await self.get_branch_head_oid(branch)
            variables["input"]["expectedHeadOid"] = head_oid
            await self._client.execute(commit_query, variables=variables)

        await retry_async(
            _execute,
            attempts=3,
            retry_exceptions=(TransportQueryError,),
            sleeptime_kwargs={"delay_factor": 0},
        )

    async def get_files(
        self,
        files: Union[str, List[str]],
        branch: Optional[str] = None,
        files_per_request: int = 200,
    ) -> Dict[str, Union[str, None]]:
        """Get the contents of the specified files.

        Args:
            files (List): The list of files to retrieve.
            branch (str): The branch to retrieve the files from. Uses the
                repository's default branch if unspecified.
            files_per_request (int): The number of files to request per GraphQL
                call. When fetching larger files, this number may need to be
                decreased to avoid timeouts. Defaults to 200.

        Returns:
            Dict: The dictionary of file contents of the form `{<path>: <contents>}`.
        """
        branch = branch or "HEAD"

        if isinstance(files, str):
            files = [files]

        query = Template(dedent("""
            query getFileContents {
              repository(owner: "$owner", name: "$repo") {
                  $fields
              }
            }
            """))
        field = Template(dedent("""
            $name: object(expression: "$branch:$file") {
              ... on Blob {
                text
              }
            }
            """))
        # Many characters (slashes, dashes, dots, and more) are not supported
        # in graphql key names. Additionally, key names have a maximum length
        # of 320 characters. To avoid running afoul of these things, we map
        # file paths to their hashes, and use the hashes as the key names
        # in the query.
        aliases = {}
        ret: Dict[str, Union[str, None]] = {}

        # yields the starting index for each batch
        for i in range(0, len(files), files_per_request):
            fields = []
            # iterate over only the files in the current batch
            for f in files[i : i + files_per_request]:
                # Graphql assumes that any string that starts with a digit is an
                # integer, which will cause errors when the query is submitted.
                # We force these hashes to start with a letter to avoid hitting
                # this.
                hash_ = "a" + hashlib.md5(f.encode()).hexdigest()
                aliases[hash_] = f
                fields.append(field.substitute(branch=branch, file=f, name=hash_))

            str_query = query.substitute(
                owner=self.owner, repo=self.repo, fields=",".join(fields)
            )

            contents = (await self._client.execute(str_query))["repository"]
            for k, v in contents.items():
                # Map the key names (which are the hashes we set-up above) back
                # to their actual file paths.
                name = aliases[k]
                if v is None:
                    ret[name] = None
                else:
                    ret[name] = v["text"]

        return ret

    async def _rest(
        self, method: str, path: str, data: Optional[Dict[str, Any]] = None, params: Optional[Dict[str, Any]] = None, allow_404: bool = False
    ) -> Any:
        """Make a request to Github's REST API.

        Args:
            method (str): The HTTP method.
            path (str): The path of the request, relative to the API root.
            data (Dict): Data to send as a JSON body (optional).
            params (Dict): Query string parameters (optional).
            allow_404 (bool): Return ``None`` instead of raising when the resource
                doesn't exist.

        Returns:
            The decoded JSON response, or ``None`` if there is no content.
        """
        kwargs: Dict[str, Any] = {}
        if data is not None:
            kwargs["data"] = json.dumps(data)
            kwargs["headers"] = {"Content-Type": "application/json"}
        if params:
            kwargs["params"] = params

        response = await self._client.request(method, path, **kwargs)
        async with response:
            if allow_404 and response.status == 404:
                return None
            response.raise_for_status()
            if response.status == 204:
                return None
            return await response.json()

    async def create_issue_comment(self, issue_number: int, body: str) -> Dict[str, Any]:
        """Comment on an issue or pull request.

        Args:
            issue_number (int): The number of the issue or pull request.
            body (str): The contents of the comment.

        Returns:
            Dict: The created comment.
        """
        return await self._rest("POST", f"repos/{self.owner}/{self.repo}/issues/{issue_number}/comments", data={"body": body})

    async def get_release_by_tag(self, tag: str) -> Optional[Dict[str, Any]]:
        """Get the release associated with a tag.

        Args:
            tag (str): The name of the tag.

        Returns:
            Dict: The release, or ``None`` if there is no release for this tag.
        """
        return await self._rest("GET", f"repos/{self.owner}/{self.repo}/releases/tags/{tag}", allow_404=True)

    async def create_release(self, **fields: Any) -> Dict[str, Any]:
        """Create a release.

        Args:
            fields: The release attributes, e.g. ``tag_name``, ``name``, ``body``,
                ``target_commitish``, ``draft`` and ``prerelease``.

        Returns:
            Dict: The created release.
        """
        return await self._rest("POST", f"repos/{self.owner}/{self.repo}/releases", data=fields)

    async def update_release(self, release_id: int, **fields: Any) -> Dict[str, Any]:
        """Update a release.

        Args:
            release_id (int): The ID of the release.
            fields: The release attributes to update.

        Returns:
            Dict: The updated release.
        """
        return await self._rest("PATCH", f"repos/{self.owner}/{self.repo}/releases/{release_id}", data=fields)

    async def get_release_assets(self, release_id: int, per_page: int = 100) -> List[Dict[str, Any]]:
        """Get all assets attached to a release.

        Args:
            release_id (int): The ID of the release.
            per_page (int): The number of assets to fetch per request.

        Returns:
            List: The assets of the release.
        """
        assets: List[Dict[str, Any]] = []
        page = 1
        while True:
            batch = await self._rest("GET", f"repos/{self.owner}/{self.repo}/releases/{release_id}/assets", params={"per_page": per_page, "page": page})
            assets.extend(batch)
            if len(batch) < per_page:
                return assets
            page += 1

    async def delete_release_asset(self, asset_id: int) -> None:
        """Delete a release asset.

        Args:
            asset_id (int): The ID of the asset.
        """
        await self._rest("DELETE", f"repos/{self.owner}/{self.repo}/releases/assets/{asset_id}")

    async def upload_release_asset(self, release: Dict[str, Any], name: str, path: Union[str, Path], content_type: Optional[str] = None) -> Dict[str, Any]:
        """Upload a file as a release asset.

        Args:
            release (Dict): The release, as returned by ``get_release_by_tag``.
            name (str): The name of the asset.
            path (str): The path of the file to upload.
            content_type (str): The content type of the asset. Defaults to
                ``application/octet-stream``.

        Returns:
            Dict: The created asset.
        """
        # `upload_url` is a URI template, e.g. `https://uploads.github.com/.../assets{?name,label}`.
        url = release["upload_url"].split("{", 1)[0]
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {await self._client.get_token()}",
            "Content-Type": content_type or "application/octet-stream",
        }
        async with aiohttp.ClientSession() as session:
            with open(path, "rb") as fh:
                async with session.post(url, params={"name": name}, data=fh, headers=headers) as response:
                    response.raise_for_status()
                    return await response.json()

    async def get_branch_head_oid(self, branch: str) -> str:
        """Get the revision of the tip of the given branch.
        Args:
            branch (str): The branch to find the revision for.

        Returns: The revision of the tip of the given branch.
        """

        oid_query = Template("""
            query getLatestCommit {
              repository(owner: "$owner", name: "$repo") {
                object(expression: "$branch") {
                  oid
                }
              }
            }
            """)
        str_oid_query = oid_query.substitute(
            owner=self.owner, repo=self.repo, branch=branch
        )

        repo = (await self._client.execute(str_oid_query))["repository"]
        if "object" not in repo:
            raise UnknownBranchError(f"branch '{branch}' not found in repo!")

        return repo["object"]["oid"]

    async def get_file_listing(
        self,
        paths: Union[str, List[str]] = "",
        branch: Optional[str] = None,
        depth_per_query=5,
        paths_per_query=1,
    ) -> List[str]:
        """Get the recursive file and directory listings of the given path on
        the given branch, `depth_per_query` levels deep at a time.

        Args:
            paths (str or List[str]): The path, relative to the root of the repository, to
                fetch file listings for. Fetches the listings for the entire
                repository if not given.
            branch (str): The branch to find file listings for. If not given,
                `HEAD` is used.
            depth_per_query (int): The number of directories deep to query
                with each request to the GraphQL API. Repositories containing
                very large numbers of files or directories will need to use
                lower `depth_per_query` values to avoid timeouts.
            paths_per_query (int): The maximum number of paths included
                in a single GraphQL request. Lower values reduce the risk of
                timeouts when querying repositories with a very large number of
                files or directories , but higher values will decrease the number
                of total GraphQL queries issued.
        """

        branch = branch or "HEAD"

        if isinstance(paths, list) and not len(paths):
            raise EmptyPathError("Empty path lists are not supported.")

        if isinstance(paths, str):
            paths = [paths]

        excess_paths = []
        if len(paths) > paths_per_query:
            excess_paths = paths[paths_per_query:]
            paths = paths[:paths_per_query]

        leaf_expr = dedent("""
                    ... on Tree {
                      entries {
                        name
                        type
                      }
                    }
                    """)
        recursive_expr = Template(dedent("""
                    ... on Tree {
                      entries {
                        name
                        type
                        object {
                          $obj_expr
                        }
                      }
                    }
                    """))
        file_expr = leaf_expr
        for _ in range(depth_per_query - 1):
            file_expr = recursive_expr.substitute(obj_expr=file_expr)

        # Use aliases here because `path` may contain characters not allowed in keys.
        # This ensures we avoid invalid identifiers and makes lookups safe.
        object_queries = []
        for i, path in enumerate(paths):
            alias = f"path{i}"
            object_queries.append(
                f'{alias}: object(expression: "{branch}:{path}") {{ {file_expr} }}'
            )

        query = Template(dedent("""
            query RepoFiles {
              repository(owner: "$owner", name: "$repo") {
                $objects
              }
            }
                """))

        str_query = query.substitute(
            owner=self.owner, repo=self.repo, objects="\n".join(object_queries)
        )

        # Fetch all of the file listings in `path` up to `depth_per_query`
        resp = await self._client.execute(str_query)

        # Process the returing entries
        # Any subtrees that were not fully traversed will be returned in `refetches`
        # We need to refetch data starting at each of these subtrees to ensure we
        # don't miss anything.

        files = []
        refetches = excess_paths
        repo_data = resp["repository"]
        for i, path in enumerate(paths):
            alias = f"path{i}"
            node = repo_data.get(alias)
            if not node:
                continue
            entries = node.get("entries")
            files_, refetches_ = self._process_file_listings(entries, prefix=Path(path))
            refetches.extend([str(reftch) for reftch in refetches_])
            files.extend(files_)

        if refetches:
            refetch_files = await self.get_file_listing(
                refetches, branch, depth_per_query, paths_per_query
            )
            files.extend(refetch_files)

        return files

    def _process_file_listings(
        self, entries: List[Dict[str, Any]], prefix: Path = Path("")
    ) -> Tuple[List[str], List[Path]]:
        """Process the `entries` from a response from a `get_file_listings` query.

        Args:
            entries (List): A list of entries returned from `get_file_listings` query.
            prefix (Path): A prefix to apply to each entry. This should be the same as
                the `path` given to `get_file_listings` in order to ensure paths are correct.

        Returns: A tuple of `files` and `refetches`. Files are a list of all `blob` entries
            found. Refetches are a list of all `tree` entries found that whose contents
            were not in the `entries` given. Both of these lists returned paths relative to
            `prefix`.
        """

        files = []
        refetches = []
        for entry in entries:
            name = prefix / entry["name"]
            if entry["type"] == "blob":
                # blobs are just files, easy!
                files.append(str(name))
            elif entry["type"] == "tree":
                # trees are directories.
                if "object" in entry:
                    # if there's an `object` in the entry it means we've fetched the
                    # directory contents; we just need to pull out its files & refetches
                    files_, refetches_ = self._process_file_listings(
                        entry["object"].get("entries", []), name
                    )
                    files.extend(files_)
                    refetches.extend(refetches_)
                else:
                    # if there's no `object` in the entry it means this directory
                    # was deep enough in the query that its contents were not fetched
                    # if the caller wants them, it will need to requery for them.
                    refetches.append(name)

        return files, refetches
