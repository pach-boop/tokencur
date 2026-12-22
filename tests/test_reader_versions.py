"""A reader's versions move when what it gives does, and only then.

A log file is read once per ``read_version`` and joined once per
``join_version`` (ADR 0024). Forgetting to raise one leaves figures from
older code in every ledger; raising one for nothing has every user's logs
read again. Neither shows in any other test, so the code behind each version
and what it makes of some logs are on record here.
"""

import ast
import hashlib
import json
import shutil
import symtable
import sys
from contextlib import closing
from functools import cache
from pathlib import Path

import pytest
from test_incremental import TRANSCRIPTS, _json_lines

import tokencur
from tokencur import incremental, ledger
from tokencur.ingest import claude_code, codex, kimi_code

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE = Path(tokencur.__file__).parent

#: Each version, the code behind it and what that gives, as fingerprints.
KNOWN = {
    ("claude-code", "read"): (1, "8b5ce9ec0a38d889", "50f01cf0d930e072"),
    ("claude-code", "join"): (1, "7ddaa74847db440c", "1d321cb986008465"),
    ("codex", "read"): (2, "324b97fced4e969a", "381a821eacaef67b"),
    ("codex", "join"): (1, "ee9075a989c85c68", "cf69a4ac24ccd512"),
    ("kimi-code", "read"): (1, "960a8ccd47e7d99d", "b5848129e4ec6a55"),
    ("kimi-code", "join"): (1, "cf54208a3928a3d0", "24625dbead040dad"),
}
READERS = {r.source: r for r in incremental.READERS.values()}
MODULES = {r.source: m for m in (claude_code, codex, kimi_code) for r in [m.READER]}
#: What each version covers: these fields of the reader, and for the join
#: how its records are written, which decides what the ledger holds of them.
COVERS = {
    "read": ("read", "load"),
    "join": ("files", "links", "join", "stubs"),
}
WRITERS = (("tokencur.ledger", "upsert"), ("tokencur.ledger", "keep_limit_hits"))

ASK = """
The code behind {kind}_version {version} of the {source} reader changed.
Could it give {gives} than before, for some log?
- Yes: raise {kind}_version in its READER.
- No: leave it.
Then put this in KNOWN, in {here}:
    ("{source}", "{kind}"): {found},
"""
GIVES = {"read": "a file another part", "join": "the ledger something else"}


@pytest.mark.parametrize("kind", COVERS)
@pytest.mark.parametrize("source", READERS)
def test_a_reader_that_changes_asks_whether_its_version_does(source, kind, tmp_path):
    version = getattr(READERS[source], f"{kind}_version")
    code, given = _code_behind(source, kind), _given(source, kind, tmp_path)
    known_version, known_code, known_given = KNOWN[source, kind]
    found = (version, code, given)
    message = ASK.format(
        kind=kind,
        version=version,
        source=source,
        gives=GIVES[kind],
        here=Path(__file__).name,
        found=json.dumps(found).replace("[", "(").replace("]", ")"),
    )
    if version == known_version:
        assert given == known_given, f"It does, for the logs here: raise it.{message}"
    assert found == (known_version, known_code, known_given), message


NOTHING, READ, JOIN = set(), {"read"}, {"join"}
EDITS = {
    "a property of a record": (
        "records.py",
        "    @property\n    def date(self)",
        "    @property\n    def new(self) -> int:\n        return 1\n\n"
        "    @property\n    def date(self)",
        NOTHING,
    ),
    "a field of a record": (
        "records.py",
        '    cwd: str = ""\n',
        '    cwd: str = ""\n    new: str = ""\n',
        READ | JOIN,
    ),
    "a comment and a docstring": (
        "ingest/claude_code.py",
        '    """Read one transcript\'s lines into its part."""\n',
        '    """Other words."""\n    # And more.\n',
        NOTHING,
    ),
    "another command's code in the same module": (
        "ingest/claude_code.py",
        "def meter_readings(path: Path | None = None)",
        "def meter_readings(path: Path | None = None, more: int = 1)",
        NOTHING,
    ),
    "a helper of the reading in another module": (
        "ingest/fields.py",
        "def count(value: object)",
        "def count(value: object, more: int = 1)",
        READ,
    ),
    "a constant of the join": (
        "ingest/claude_code.py",
        "_COUNTERS_LEAD = timedelta(minutes=10)",
        "_COUNTERS_LEAD = timedelta(minutes=20)",
        JOIN,
    ),
    "how a record is written": (
        "ledger.py",
        "def _without_copies(conn: sqlite3.Connection, rows: list[tuple])",
        "def _without_copies(conn: sqlite3.Connection, rows: list)",
        JOIN,
    ),
    "a step of a migration": (
        "ledger.py",
        "PRAGMA user_version = 11",
        "PRAGMA user_version = 12",
        NOTHING,
    ),
}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
def test_only_code_that_can_matter_asks(edit, tmp_path, monkeypatch):
    file, old, new, asks = edit
    package = tmp_path / "tokencur"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
    text = (package / file).read_text(encoding="utf-8")
    assert text.count(old) == 1
    (package / file).write_text(text.replace(old, new), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "PACKAGE", package)
    _defined.cache_clear()
    try:
        changed = {
            kind
            for kind in COVERS
            if _code_behind("claude-code", kind) != KNOWN["claude-code", kind][1]
        }
    finally:
        _defined.cache_clear()
    assert changed == asks


# What a version covers, as code.


@cache
def _defined(module: str) -> dict[str, ast.AST | tuple[str, str]]:
    """What a module defines at its top level: a syntax tree by name, or for
    a name of tokencur's it imports, where that comes from."""
    path = PACKAGE.joinpath(*module.split(".")[1:])
    source = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
    found: dict[str, ast.AST | tuple[str, str]] = {}
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef | ast.ClassDef):
            found[node.name] = node
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for name in (n for target in targets for n in ast.walk(target)):
                if isinstance(name, ast.Name):
                    found[name.id] = node
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "tokencur"
        ):
            for alias in node.names:
                found[alias.asname or alias.name] = str(node.module), alias.name
    return found


def _is_module(name: str) -> bool:
    path = PACKAGE.joinpath(*name.split(".")[1:])
    return path.is_dir() or path.with_suffix(".py").exists()


def _code_behind(source: str, kind: str) -> str:
    """The fingerprint of the code that the version ``kind`` of a reader
    covers: that of the reader's fields and of all they use in tokencur."""
    module = MODULES[source].__name__
    reader = _defined(module)["READER"]
    names = list(WRITERS) if kind == "join" else [(module, "_FilePart")]
    # Kept parts are JSON: how a part becomes that is part of reading it.
    used = {"to_json"} if kind == "read" else set()  # methods, by name
    code: dict[tuple[str, str], object] = {}
    classes: dict[tuple[str, str], ast.ClassDef] = {}

    def add(module: str, name: str, node: ast.AST) -> None:
        if (module, name) in code:
            return
        code[module, name] = _shape(node)
        names.extend((module, each) for each in _global_names(node))
        for each in ast.walk(node):
            if isinstance(each, ast.Attribute):
                used.add(each.attr)
                if isinstance(each.value, ast.Name):  # maybe a module's
                    origin = _defined(module).get(each.value.id)
                    if isinstance(origin, tuple) and _is_module(".".join(origin)):
                        names.append((".".join(origin), each.attr))

    for field in reader.value.keywords:
        if field.arg in COVERS[kind]:
            add(module, f"READER.{field.arg}", field.value)
    while names:
        while names:
            where, name = names.pop()
            found = _defined(where).get(name)
            if isinstance(found, tuple):
                if not _is_module(".".join(found)):
                    names.append(found)
            elif isinstance(found, ast.ClassDef):
                classes[where, name] = found
            elif found is not None:
                add(where, name, found)
        # Of a class: what it is, its fields, and the methods named so far.
        for (where, name), found in classes.items():
            add(where, name, ast.Tuple([*found.bases, *found.decorator_list]))
            body = found.body[1:] if _is_docstring(found.body) else found.body
            fields = [m for m in body if not isinstance(m, ast.FunctionDef)]
            add(where, f"{name}.fields", ast.Module(fields, []))
            for method in (m for m in body if isinstance(m, ast.FunctionDef)):
                if method.name in used or method.name.startswith("__"):
                    add(where, f"{name}.{method.name}", method)
    return _fingerprint(sorted(code.items()))


def _global_names(node: ast.AST) -> set[str]:
    """The names a piece of code looks up in its module."""
    top = symtable.symtable(ast.unparse(node), "code", "exec")
    tables, names = [top], set()
    for table in tables:
        tables += table.get_children()
        names |= {
            symbol.get_name()
            for symbol in table.get_symbols()
            if symbol.is_referenced() and (table is top or symbol.is_global())
        }
    return names


def _fingerprint(what: object) -> str:
    return hashlib.sha256(repr(what).encode()).hexdigest()[:16]


#: Fields of a syntax tree that say nothing of what the code does, or that
#: only some versions of Python have.
_SILENT = {"ctx", "kind", "type_comment", "type_params"}


def _shape(node: object) -> object:
    """A syntax tree by what it does: without places, comments, docstrings."""
    if isinstance(node, list):
        return [_shape(each) for each in node]
    if not isinstance(node, ast.AST):
        return repr(node)
    fields = {}
    for name, value in ast.iter_fields(node):
        if name == "body" and isinstance(value, list) and _is_docstring(value):
            value = value[1:]
        if name not in _SILENT and value is not None and value != []:
            fields[name] = _shape(value)
    return type(node).__name__, sorted(fields.items())


def _is_docstring(body: list) -> bool:
    first = body[0] if body else None
    return (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    )


# What a version covers, as what it gives.


def _given(source: str, kind: str, home: Path) -> str:
    """The fingerprint of what a reader makes of the fixtures' logs, and of
    the transcripts that depend on one another: each file's part, or what
    the ledger holds once they are joined."""
    reader = READERS[source]
    ingest = {r.source: i for i, r in incremental.READERS.items()}[source]
    roots = [FIXTURES / logs / source for logs in ("logs", "logs-real")]
    if source == "claude-code":
        for name, lines in TRANSCRIPTS.items():
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_json_lines(lines), encoding="utf-8")
        roots += [home / "projects", home / "other"]
    files = [(root, path) for root in roots for path in reader.files(root)]
    parts = [reader.read(root, path) for root, path in files]
    if kind == "read":
        return _fingerprint([_plain(part) for part in parts])
    names = [path.relative_to(root).as_posix() for root, path in files]
    links = [sorted(reader.links(part)) for part in parts]
    incremental.take_in([(root, ingest) for root in roots], home / "ledger.sqlite3")
    with closing(ledger.connect(home / "ledger.sqlite3")) as conn:
        held = [
            conn.execute(query).fetchall()
            for query in (
                f"SELECT {', '.join(ledger._FIELDS)}, moment, hour FROM usage "
                "ORDER BY source, record_id",
                f"SELECT {', '.join(ledger._LIMIT_FIELDS)} FROM limit_hits "
                "ORDER BY source, record_id",
                "SELECT path, stubs FROM scanned_files WHERE stubs != '{}'",
            )
        ]
    stubs = sorted((Path(path).name, stubs) for path, stubs in held.pop())
    return _fingerprint([names, links, held, stubs])


def _plain(part: object) -> object:
    return json.dumps(part.to_json(), sort_keys=True) if part else None
