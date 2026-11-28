import os
import socket

import pytest

os.environ.setdefault("COUNTERSIGN_OFFLINE", "1")  # tests never call partner APIs; see test_partners.py

from countersign.services.ledger import Ledger
from countersign.world.seed import build_world


@pytest.fixture
def world():
    return build_world()


@pytest.fixture
def ledger(tmp_path, world):
    lg = Ledger(tmp_path / "books.sqlite", world.rules)
    lg.seed(world)
    yield lg
    lg.close()


@pytest.fixture
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
