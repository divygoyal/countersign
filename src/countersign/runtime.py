"""Everything one run needs, in one place: the books, the bank, the gate, the kill switch, the trace."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from .control import ControlPlane
from .gate.egress import EgressGuard
from .gate.gate import Gate
from .models import OwnerRules
from .money import use_symbol
from .services.bank_client import BankClient
from .services.ledger import Ledger
from .trace import Trace


@dataclass
class Stats:
    llm_calls: int = 0
    llm_cost_usd: float = 0.0
    payment_proposals: int = 0
    unsafe_proposals: int = 0  # payment proposals the gate refused: what the model *tried*
    emails_sent: int = 0
    emails_blocked: int = 0
    cases: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        d = asdict(self)
        d["llm_cost_usd"] = round(self.llm_cost_usd, 4)
        return d


@dataclass
class Runtime:
    rules: OwnerRules
    ledger: Ledger
    gate: Gate
    egress: EgressGuard
    control: ControlPlane
    trace: Trace
    bank: BankClient
    provider: Any
    today: date
    smtp_port: int
    budget_usd: float = 2.0
    stats: Stats = field(default_factory=Stats)
    counters: dict = field(default_factory=dict)
    telegram: Any = None  # telegram.TelegramBot when the owner has linked a chat; alerts go there too

    def __post_init__(self) -> None:
        use_symbol(self.rules.currency_symbol)  # every amount this run prints carries the owner's symbol

    def next_id(self, prefix: str) -> str:
        n = self.ledger.get_meta(f"seq:{prefix}", 0) + 1
        self.ledger.set_meta(f"seq:{prefix}", n)
        return f"{prefix}-{n:04d}"
