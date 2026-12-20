"""RF fixtures for a dedicated EmbeddedCI agent."""
import os

import pytest

from .client import ENV_CONNECTION, ENV_TOKEN, RF


def pytest_addoption(parser):
    group = parser.getgroup("rf", "EmbeddedCI RF options")
    group.addoption("--rf", help=f"RF agent host, URL, embeddedci:<name> or discover ({ENV_CONNECTION})")
    group.addoption("--rf-token", help=f"RF API token (prefer {ENV_TOKEN})")
    group.addoption("--rf-lease", default="pytest", help="Lease name for this session, empty for inventory only")
    parser.addini("rf", "Default RF connection", default="")


@pytest.fixture(scope="session")
def rf_connection(pytestconfig):
    connection = (pytestconfig.getoption("rf") or pytestconfig.getini("rf")
                  or os.environ.get(ENV_CONNECTION, "")).strip()
    if not connection:
        pytest.skip(f"no RF agent configured, pass --rf or set {ENV_CONNECTION}")
    return connection


@pytest.fixture(scope="session")
def rf(pytestconfig, rf_connection):
    with RF(rf_connection, token=pytestconfig.getoption("rf_token"),
            lease=pytestconfig.getoption("rf_lease") or None) as client:
        yield client
