"""The documentation says what the repository holds: links, `TODO(pey-docs)` and licenses.

These tests read files only. They keep three promises of the handover from going stale:
every link between pages leads somewhere, every assumption about Pey's API that is marked
in the code is listed in `docs/known-gaps.md`, and every package that goes into the Lambda
functions is named, with its license, in `HANDOVER.md`.
"""

import re
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PAGES = sorted(
    [
        REPO / "README.md",
        REPO / "HANDOVER.md",
        REPO / "CLAUDE.md",
        *(REPO / "docs").glob("*.md"),
        *(REPO / ".claude" / "rules").glob("*.md"),
    ]
)
KNOWN_GAPS = REPO / "docs" / "known-gaps.md"
HANDOVER = REPO / "HANDOVER.md"

# Where code that could carry a marker lives, and what is never ours inside it.
CODE_ROOTS = ("backend", "plugin", "infra", "docker", "e2e")
NOT_OURS = {
    ".venv",
    "__pycache__",
    "build",
    "cdk.out",
    "node_modules",
    "playwright-report",
    "test-results",
    "tests",
    "vendor",
}
CODE_SUFFIXES = {".py", ".php", ".js", ".ts", ".sh", ".json", ".yml", ".toml"}
MARKER = "TODO(pey-docs)"
# A marker's comment names its entry within these many lines, itself included.
MARKER_REACH = 4

_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
_FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$", re.MULTILINE)
_ENTRY = re.compile(r"^(\d+)\. \*\*", re.MULTILINE)
_GAP = re.compile(r"known\s+(?:#\s*)?gap\s+(\d+)")
_ROW = re.compile(r"^\| (\d+) \| [^|]+ \| ([^|]+) \|$", re.MULTILINE)


def _text(page: Path) -> str:
    return page.read_text(encoding="utf-8")


def _prose(page: Path) -> str:
    """A page without its code blocks, where brackets and hashes mean something else."""
    return _FENCE.sub("", _text(page))


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub gives the headings of a page."""
    anchors = set()
    for heading in _HEADING.findall(_prose(page)):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
        kept = "".join(c for c in plain.lower() if c.isalnum() or c in " -_")
        anchors.add(kept.replace(" ", "-"))
    return anchors


def _links() -> list[tuple[Path, str]]:
    return [
        (page, target)
        for page in PAGES
        for target in _LINK.findall(_prose(page))
        if not target.startswith(("http://", "https://", "mailto:"))
    ]


def test_there_are_pages_and_links_to_check() -> None:
    assert HANDOVER in PAGES
    assert KNOWN_GAPS in PAGES
    assert len(_links()) > 50


@pytest.mark.parametrize(
    ("page", "target"), _links(), ids=lambda value: value.name if isinstance(value, Path) else value
)
def test_a_link_between_pages_leads_somewhere(page: Path, target: str) -> None:
    path, _, anchor = target.partition("#")
    destination = (page.parent / path).resolve() if path else page

    assert destination.exists(), f"{page.name} links to {target}, which does not exist"
    if anchor:
        assert destination.suffix == ".md", f"{page.name}: {target} names a part of a non-page"
        assert anchor in _anchors(destination), (
            f"{page.name} links to {target}, and {destination.name} has no such heading"
        )


def test_every_page_of_the_docs_is_listed_in_the_readme_and_the_handover() -> None:
    for index in (REPO / "README.md", HANDOVER):
        listed = {target.partition("#")[0] for page, target in _links() if page == index}
        for page in (REPO / "docs").glob("*.md"):
            assert f"docs/{page.name}" in listed, f"{index.name} does not link to docs/{page.name}"


def _code_files() -> list[Path]:
    found = []
    for root in CODE_ROOTS:
        for path in (REPO / root).rglob("*"):
            relative = path.relative_to(REPO)
            if path.suffix not in CODE_SUFFIXES or NOT_OURS & set(relative.parts):
                continue
            if path.is_file():
                found.append(path)
    return found


def _markers() -> dict[tuple[int, str], int]:
    """How many markers each (entry, file) has. Entry 0 is a marker that names none."""
    counted: dict[tuple[int, str], int] = {}
    for path in _code_files():
        lines = _text(path).splitlines()
        for number, line in enumerate(lines):
            if MARKER not in line:
                continue
            comment = " ".join(lines[number : number + MARKER_REACH])
            gap = _GAP.search(comment)
            key = (int(gap.group(1)) if gap else 0, path.relative_to(REPO).as_posix())
            counted[key] = counted.get(key, 0) + 1
    return counted


def _listed() -> set[tuple[int, str]]:
    """The (entry, file) pairs of the table that closes `known-gaps.md`."""
    table = _text(KNOWN_GAPS).split("## Where each assumption is in the code")[1]
    return {
        (int(entry), path)
        for entry, files in _ROW.findall(table)
        for path in re.findall(r"`([^`]+)`", files)
    }


def test_the_code_has_markers_and_each_names_its_entry() -> None:
    markers = _markers()

    assert markers, "no TODO(pey-docs) was found: is the search looking in the right place?"
    unnumbered = sorted(path for (entry, path) in markers if entry == 0)
    assert not unnumbered, f'a {MARKER} without "known gap <n>" next to it: {unnumbered}'


def test_every_marker_is_listed_in_known_gaps_and_nothing_else_is() -> None:
    marked = set(_markers())
    listed = _listed()

    assert marked - listed == set(), "marked in the code and missing from docs/known-gaps.md"
    assert listed - marked == set(), "listed in docs/known-gaps.md and not marked in the code"


def test_every_marker_names_an_entry_that_exists() -> None:
    entries = {int(number) for number in _ENTRY.findall(_text(KNOWN_GAPS))}

    assert entries == set(range(1, len(entries) + 1)), "the entries are not numbered in a row"
    assert {entry for entry, _ in _markers()} <= entries


def _lambda_packages() -> set[str]:
    """What `uv.lock` installs for the backend outside its development group."""
    lock = tomllib.loads(_text(REPO / "backend" / "uv.lock"))
    packages = {package["name"]: package for package in lock["package"]}
    (project,) = (
        name for name, package in packages.items() if "virtual" in package.get("source", {})
    )
    wanted, queue = set[str](), [project]
    while queue:
        for dependency in packages[queue.pop()].get("dependencies", []):
            name = dependency["name"]
            if name not in wanted:
                wanted.add(name)
                queue.append(name)
    return wanted


def test_the_handover_names_every_package_that_goes_into_the_functions() -> None:
    section = _text(HANDOVER).split("### Packaged into the Lambda functions")[1]
    section = section.split("\n### ")[0]
    rows = [line.split("|") for line in section.splitlines() if line.startswith("| ")][2:]
    named = {name.strip() for row in rows for name in row[1].split(",")}
    licensed = {name.strip() for row in rows for name in row[1].split(",") if row[2].strip()}
    packages = _lambda_packages()

    assert "boto3" in packages, "the lock file was not read as expected"
    assert packages - named == set(), "installed into the functions and not in HANDOVER.md"
    assert named - packages == set(), "in HANDOVER.md and no longer installed"
    assert licensed == named
