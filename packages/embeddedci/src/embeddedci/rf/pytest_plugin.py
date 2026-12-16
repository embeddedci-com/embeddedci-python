"""Function-scoped, automatically renewed RF lease."""
import pytest

from . import RF


def pytest_addoption(parser):
    group = parser.getgroup("benchpod-rf")
    group.addoption("--rf", help="RF agent origin or discover (RF_CONNECTION)")
    group.addoption("--rf-token", help="RF token (prefer RF_TOKEN)")


@pytest.fixture
def rf(request):
    with RF(request.config.getoption("--rf"), token=request.config.getoption("--rf-token"),
            lease=request.node.nodeid[-128:]) as client:
        yield client
