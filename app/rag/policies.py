import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

# Tells how to order rules, not what to do with an invoice, so it is an instruction to the decision
# step and would only take a slot from a rule that applies.
NOT_RETRIEVED = {"AP-01 §1.2"}


@dataclass(frozen=True)
class Section:
    section_id: str  # For example "AP-04 §4.1".
    title: str
    text: str
    effective_date: date


def load_sections(directory: Path) -> list[Section]:
    """One chunk per policy section, so a rule is never cut off from its condition."""
    sections = []
    for path in sorted(directory.glob("*.md")):
        content = path.read_text()
        header = dict(re.findall(r"^(\w+): (.+)$", content.split("---")[1], re.M))
        for number, title, text in re.findall(
            r"^## (\S+) (.+?)\n+(.+?)(?=\n## |\Z)", content, re.M | re.S
        ):
            section_id = f"{header['policy_id']} §{number}"
            if section_id not in NOT_RETRIEVED:
                effective = date.fromisoformat(header["effective_date"])
                sections.append(Section(section_id, title, text.strip(), effective))
    return sections
