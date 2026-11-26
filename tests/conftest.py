import os
import tempfile

import pytest

# Point the app at an isolated database before it is imported.
_tmp = tempfile.NamedTemporaryFile(prefix="coldstore-test-", suffix=".db", delete=False)
_tmp.close()
os.environ["COLD_STORE_DB"] = _tmp.name

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c
