"""Skills: owner-written instructions in skills/<folder>/SKILL.md. Read-only at runtime."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str


def _parse(text: str) -> Skill:
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0].strip() != "---" or "---" not in [line.strip() for line in lines[1:]]:
        raise ValueError("must start with a header between two --- lines")
    end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    header = {}
    for line in lines[1:end]:
        key, colon, value = line.partition(":")
        if colon:
            header[key.strip().lower()] = value.strip().strip("\"'")
    body = "\n".join(lines[end + 1:]).strip()
    if not header.get("name") or not header.get("description") or not body:
        raise ValueError("needs a name, a description and instructions below the header")
    return Skill(header["name"], header["description"], body)


def load_skills(skills_dir: Path) -> tuple[dict[str, Skill], list[str]]:
    """(skills by name, problems). Invalid skills are skipped and reported."""
    skills: dict[str, Skill] = {}
    problems: list[str] = []
    root = Path(skills_dir)
    if not root.is_dir():
        return skills, problems
    for path in sorted(root.glob("*/SKILL.md")):
        label = f"{path.parent.name}/SKILL.md"
        try:
            # A link must not pull in a file from elsewhere, such as .env.
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("points outside the skills folder")
            skill = _parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as e:
            problems.append(f"{label}: {e}")
            continue
        if skill.name in skills:
            problems.append(f"{label}: another skill is already named {skill.name!r}")
            continue
        skills[skill.name] = skill
    return skills, problems
