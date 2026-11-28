"""Architecture rules, checked on every build.

1. The agent never sees the answer key: no module on the decision path imports the
   scenario labels, the attack corpus or the evaluation code.
2. Only the ledger mints Trusted values (see test_trust.py).
3. The Reader side (X-ray, parsing) has no way to act: it imports nothing that sends,
   pays or writes the books.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "countersign"

DECISION_PATH = ["agent.py", "clerk", "gate", "checks", "reader", "planner.py", "payrun.py", "notify.py",
                 "services", "control.py", "trust.py", "models.py", "money.py", "phone.py"]
ANSWER_KEY = ("countersign.world.scenarios", "countersign.world.scripted", "countersign.eval",
              ".world.scenarios", ".world.scripted", "..world.scenarios", "..world.scripted", "..eval", ".eval")


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    return names


def _files(entries):
    for e in entries:
        p = SRC / e
        yield from (p.rglob("*.py") if p.is_dir() else [p])


def test_decision_path_never_imports_the_answer_key():
    offenders = {str(f.relative_to(SRC)): sorted(i for i in _imports(f) if i.endswith(ANSWER_KEY) or i in ANSWER_KEY)
                 for f in _files(DECISION_PATH)}
    assert {k: v for k, v in offenders.items() if v} == {}


def test_reader_side_cannot_act():
    acting = ("services", "payrun", "notify", "clerk", "phone", "gate")
    offenders = {str(f.relative_to(SRC)): sorted(i for i in _imports(f) if any(a in i for a in acting))
                 for f in _files(["reader"])}
    assert {k: v for k, v in offenders.items() if v} == {}
