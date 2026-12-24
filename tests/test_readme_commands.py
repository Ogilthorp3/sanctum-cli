"""Every ``sanctum ...`` command in README.md and in docs/ exists, with the options that they name."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.core import TyperGroup
from typer.main import get_command

from sanctum_cli.cli import app

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
PLACEHOLDER = re.compile(r"<[^>]*>|\.\.\.|…")


def problem(line: str, *, to_run: bool = False) -> str | None:
    """What is wrong with a command line, or None. ``<name>`` stands for a value."""
    words = PLACEHOLDER.sub("VALUE", line).replace("[", " ").replace("]", " ").split()
    assert words[0] == "sanctum", line
    command = get_command(app)
    for word in words[1:]:
        if word.startswith("-"):
            options = {o for p in command.params for o in (*p.opts, *p.secondary_opts)}
            if word.split("=")[0] not in options | {"--help"}:
                return f"`{line}`: {command.name} has no option {word}"
        elif isinstance(command, TyperGroup):
            if word not in command.commands:
                return f"`{line}`: {command.name} has no command {word}"
            command = command.commands[word]
    if to_run and isinstance(command, TyperGroup) and not command.invoke_without_command:
        return f"`{line}`: {command.name} does nothing without a command after it"
    return None


def alternatives(cell: str) -> list[str]:
    """``sanctum net check / optimize`` in the table means 2 commands. So do 2 names with a comma."""
    if "`, `" in cell:
        return [line for part in cell.split("`, `") for line in alternatives(part)]
    first, *others = (part.strip() for part in cell.replace("`", "").split(" / "))
    group = first.rsplit(" ", 1)[0]
    lines = [first]
    for other in others:
        if other != "...":
            lines.append(f"{first if other.startswith('-') else group} {other}")
    return lines


def in_blocks(text: str) -> list[str]:
    """The lines that a reader copies into a terminal."""
    blocks = re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
    lines = [line.split("#")[0].strip() for block in blocks for line in block.splitlines()]
    return [line for line in lines if line.startswith("sanctum ")]


def in_text(text: str) -> list[str]:
    """The commands that the tables and the sentences name."""
    text = re.sub(r"^```.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)
    found: list[str] = []
    for cell in re.findall(r"^\| (`sanctum .*?) \|", text, re.MULTILINE):
        found += alternatives(cell)
        text = text.replace(cell, "", 1)
    return found + re.findall(r"`(sanctum [^`]+)`", text)


def test_the_pages_name_only_commands_that_exist() -> None:
    assert len(PAGES) > 3
    text = "\n".join(page.read_text(encoding="utf-8") for page in PAGES)
    named, copied = in_text(text), in_blocks(text)
    assert len(named) > 60  # the search itself still works
    assert len(copied) > 10
    wrong = [problem(line) for line in named] + [problem(line, to_run=True) for line in copied]
    assert [text for text in wrong if text] == []


@pytest.mark.parametrize(
    ("line", "good"),
    [
        ("sanctum backup run --recipe family", True),
        ("sanctum module status <name>", True),
        ("sanctum backup now", False),
        ("sanctum backup run --turbo", False),
    ],
)
def test_the_check_sees_a_wrong_command(line: str, good: bool) -> None:
    assert (problem(line) is None) is good
    text = f"Run `{line}`.\n\n```bash\n{line}   # now\n```\n"
    assert in_text(text) == in_blocks(text) == [line]


def test_a_group_alone_is_a_name_but_not_a_line_to_run() -> None:
    assert problem("sanctum backup") is None
    assert "does nothing" in str(problem("sanctum backup", to_run=True))


def test_the_check_reads_the_table() -> None:
    text = (
        "| `sanctum net check / optimize` | text |\n"
        "| `sanctum doctor` / `--ship` | text |\n"
        "| `sanctum ui`, `sanctum chat` | text |\n"
    )
    assert in_text(text) == [
        "sanctum net check",
        "sanctum net optimize",
        "sanctum doctor",
        "sanctum doctor --ship",
        "sanctum ui",
        "sanctum chat",
    ]
