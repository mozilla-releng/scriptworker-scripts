import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help="run tests marked 'live', which download and inspect real signed Firefox and Mozilla VPN builds (macOS only)",
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "live: downloads real signed builds from the internet; only runs with --run-live")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-live"):
        return
    skip_live = pytest.mark.skip(reason="live test; pass --run-live to run it")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)
