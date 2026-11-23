import json

import pytest
from githubscript.script import get_default_config


@pytest.fixture
def task_schema():
    with open(get_default_config()["schema_file"]) as schema_file:
        return json.load(schema_file)
