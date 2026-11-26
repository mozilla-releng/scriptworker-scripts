Change Log
==========
All notable changes to this project will be documented in this file.
This project adheres to `Semantic Versioning <http://semver.org/>`__.

[Unreleased]
------------

Added
~~~~~

 - Add an App-token-only commit action. Branches are allowlisted in the project config, and
   repository paths by ``<prefix>path:<path>`` task scopes.
 - Add a comment action that comments on issues and pull requests using the ``comment`` GitHub App.

Changed
~~~~~~~

 - Create releases with scriptworker_client's ``GithubClient`` instead of github3.py.
 - Authenticate with repository-scoped GitHub App tokens issued by Taskcluster by default, using
   the worker's credentials; retain deprecated per-project GitHub tokens until cutover.

[0.1.0] = (2021-10-25)
----------------------

Changed
~~~~~~~

 - upgraded test environment to remove python 3.7 and add python 3.9


[0.1.0] - TBD
--------------------
Initial release
