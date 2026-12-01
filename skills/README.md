# Skills

A skill is a set of instructions for the agent. To add one, create a folder here with a file
named `SKILL.md`:

    skills/
      weekly-report/
        SKILL.md

`SKILL.md` has a header with a name and a description, then the instructions:

    ---
    name: weekly-report
    description: How to put together the weekly report.
    ---
    1. Open the dashboard.
    2. Copy the three totals into the answer.

Check it with `python -m src.cli skills list`. Invalid skills are skipped and reported there.

- The agent sees every skill's name and description, and reads the instructions only when it
  asks for that skill. It has no tool to create or edit skills.
- Skill text is sent to the model. Do not put passwords, keys or other secrets in it.
- Changes apply from the next task; no restart is needed.
