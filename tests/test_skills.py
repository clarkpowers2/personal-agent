from types import SimpleNamespace

from src.approvals import Approvals
from src.cli import main
from src.config import Config
from src.extensions import Extensions
from src.skills import load_skills


def write(root, folder, text):
    (root / folder).mkdir(parents=True)
    (root / folder / "SKILL.md").write_text(text)


GOOD = "---\nname: greet\ndescription: How to greet.\n---\nSay hello politely.\n"


def test_list_and_load(tmp_path):
    root = tmp_path / "skills"
    write(root, "greet", GOOD)
    write(root, "broken", "no header here\n")
    (root / "README.md").write_text("not a skill")
    skills, problems = load_skills(root)
    assert list(skills) == ["greet"] and skills["greet"].description == "How to greet."
    assert len(problems) == 1 and problems[0].startswith("broken/SKILL.md")


def test_agent_sees_descriptions_and_loads_text_on_request(tmp_path):
    write(tmp_path / "skills", "greet", GOOD)
    extensions = Extensions.open(Config(skills_dir=tmp_path / "skills"), Approvals())
    seen = {}
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: seen.update(kw)))
    extensions.wrap_client(client).messages.create(messages=[], tools=[], system="base")
    assert "greet: How to greet." in seen["system"] and "politely" not in seen["system"]
    assert [t["name"] for t in seen["tools"]] == ["load_skill"]  # no way to write one
    tool = extensions.wrap_tool(None)
    assert tool.execute("load_skill", {"name": "greet"}).text == "Say hello politely."
    assert tool.execute("load_skill", {"name": "../../.env"}).is_error
    extensions.close()


def test_link_out_of_the_skills_folder_is_ignored(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text(GOOD)
    (tmp_path / "skills" / "linked").mkdir(parents=True)
    (tmp_path / "skills" / "linked" / "SKILL.md").symlink_to(outside)
    skills, problems = load_skills(tmp_path / "skills")
    assert skills == {} and "outside" in problems[0]


def test_cli_skills_list(tmp_path, monkeypatch, capsys):
    write(tmp_path / "skills", "greet", GOOD)
    monkeypatch.setattr("src.cli.load_config",
                        lambda **kw: Config(skills_dir=tmp_path / "skills"))
    assert main(["skills", "list"]) == 0
    assert capsys.readouterr().out.split() == ["greet", "How", "to", "greet."]
