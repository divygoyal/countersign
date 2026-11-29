import os
import socket

import pytest

os.environ.setdefault("COUNTERSIGN_OFFLINE", "1")  # tests never call partner APIs; see test_partners.py
# Tests never call a paid model, the owner's phone, their Telegram or their Gmail, whatever the
# developer's .env holds: load_dotenv never overwrites a variable that is already set, even to "".
for _k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GROQ_API_KEY", "OPENAI_COMPAT_API_KEY",
           "OPENAI_COMPAT_BASE_URL", "NTFY_TOPIC", "TELEGRAM_BOT_TOKEN", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
    os.environ[_k] = ""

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
