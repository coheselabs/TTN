import os

import pytest

from tests.fuzz import pgtmp
from tests.setup_harness.harness import Sandbox


@pytest.fixture(scope="session")
def postgres():
    # Opt-in: minutes long, so `make test` and the bundle builds skip it.
    if os.environ.get("TTN_SETUP_HARNESS") != "1":
        pytest.skip("run with `make setup-harness`")
    if not pgtmp.available():
        pytest.skip("PostgreSQL not installed")
    with pgtmp.TempPostgres(base_dir="/tmp") as pg:
        yield pg


@pytest.fixture
def sandbox(postgres):
    box = Sandbox(postgres.dsn)
    try:
        box.start_world()
        yield box
    finally:
        box.close()
