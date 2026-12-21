import json
from pathlib import Path

from app.decision.registers import load_registers
from app.models.invoice import Invoice

ROOT = Path(__file__).parent.parent
TRUTHS = [json.loads(p.read_text()) for p in sorted((ROOT / "data/samples").glob("*.json"))]
REGISTERS = load_registers(ROOT / "data/registers")


def invoice_from(truth: dict) -> Invoice:
    return Invoice(**{name: f | {"confidence": 1.0} for name, f in truth["fields"].items()})


def by_case(case: str) -> dict:
    return next(t for t in TRUTHS if t["case"] == case)
