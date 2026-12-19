import sys
import sysconfig
import typing

import modern_di
import pytest
from aiohttp import web

from modern_di_aiohttp import setup_di
from tests.dependencies import Dependencies


@pytest.fixture
def app() -> web.Application:
    application = web.Application()
    container = modern_di.Container(groups=[Dependencies])
    setup_di(application, container)
    return application


@pytest.fixture(scope="session", autouse=True)
def _check_gil_after_tests() -> typing.Iterator[None]:
    yield
    assert (
        sys.version_info < (3, 13) or not sysconfig.get_config_var("Py_GIL_DISABLED") or not sys._is_gil_enabled()  # noqa: SLF001
    ), "GIL was enabled during the test session"
