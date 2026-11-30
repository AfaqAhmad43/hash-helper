import os

import pytest

# Tests never open real windows: use Qt's offscreen platform.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def isolated_user_data(tmp_path_factory, monkeypatch):
    """Point every default data location at a disposable folder.

    Even a test that forgets to pass its own database path can therefore never
    read or write the real %LOCALAPPDATA%\\Hash-Helper user data.
    """
    sandbox = tmp_path_factory.mktemp("userdata")
    monkeypatch.setenv("HASH_HELPER_DATA_DIR", str(sandbox / "hash-helper-data"))
    monkeypatch.setenv("LOCALAPPDATA", str(sandbox / "localappdata"))
    yield sandbox
