import inspect
import json
from unittest.mock import Mock

import aiohttp
import pytest
from githubscript.script import get_default_config

# aiohttp 3.14 added a required keyword-only ``stream_writer`` argument to
# ``ClientResponse.__init__`` that aioresponses (<=0.7.8) doesn't supply. Same
# shim as scriptworker_client/tests/conftest.py; remove both once aioresponses
# ships a fix (aioresponses#289).
_response_init = aiohttp.ClientResponse.__init__
if "stream_writer" in inspect.signature(_response_init).parameters:

    def _patched_response_init(self, *args, **kwargs):
        kwargs.setdefault("stream_writer", Mock(output_size=0))
        _response_init(self, *args, **kwargs)

    aiohttp.ClientResponse.__init__ = _patched_response_init


@pytest.fixture
def task_schema():
    with open(get_default_config()["schema_files"]["release"]) as schema_file:
        return json.load(schema_file)
