"""No root-level script may make a live write at import time.

The project root is where one-off scripts get dropped, and several scripts
here write to ad accounts, feeds and sheets. A script whose write sits at
module level fires the moment anything imports it: `pytest <file>`,
`python -c "import x"`, an IDE's test discovery, or an agent "just peeking"
at it. pytest.ini narrows collection to tests/, but that guards only one of
those paths.

The rule, enforced statically (nothing here imports or runs the files): a
root .py whose MODULE-LEVEL code - anything outside def/class and the
`if __name__ == "__main__":` block - calls a write (`requests.post/put/patch/
delete`, Google Ads `mutate_*`, `.insert`, `.batchUpdate`, or a local function
that does) must start with a retirement guard: `raise SystemExit(...)` or
`sys.exit(...)` before anything else runs (after the docstring and an
`import sys`).

The fix for a NEW offender is almost always to move the work under
`if __name__ == "__main__":` behind an explicit --execute flag, which is how
every write-capable script in this repo is built. A one-off you want to keep
for the record but never run again gets the retirement guard.
"""
from __future__ import annotations

import ast
import re
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

WRITE_ATTR = re.compile(r"^(post|put|patch|delete|insert|batchUpdate|mutate\w*)$")
# Receivers whose write-named methods are not network writes.
SAFE_RECEIVERS = {"sys.path"}
# Reviewed exceptions: file -> why its module-level "write" is not one (an
# API that reads through POST, say). Keep the reason; empty is the norm.
ALLOWED: dict[str, str] = {}


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _direct_writes(node: ast.AST) -> list[tuple[int, str]]:
    out = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        name = _name(sub.func)
        if not (name and WRITE_ATTR.match(name)):
            continue
        if isinstance(sub.func, ast.Attribute) and ast.unparse(sub.func.value) in SAFE_RECEIVERS:
            continue
        out.append((sub.lineno, ast.unparse(sub.func)))
    return out


def _is_main_guard(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.If) and "__name__" in ast.unparse(stmt.test)


def import_time_writes(mod: ast.Module) -> list[tuple[int, str]]:
    """Write calls that run when the module is imported."""
    writers = {
        d.name for d in mod.body
        if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)) and _direct_writes(d)
    }
    hits: list[tuple[int, str]] = []
    for stmt in mod.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Import, ast.ImportFrom)) or _is_main_guard(stmt):
            continue
        stack = [stmt]
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue  # defined here, not run here
            if isinstance(node, ast.Call):
                name = _name(node.func)
                if name in writers:
                    hits.append((node.lineno, f"{name}() (a local function that writes)"))
            stack.extend(ast.iter_child_nodes(node))
        hits.extend(_direct_writes(stmt))
    return hits


def is_retired(mod: ast.Module) -> bool:
    """First real statement is raise SystemExit / sys.exit (docstring and a
    bare `import sys` may precede it)."""
    for stmt in mod.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                and isinstance(stmt.value.value, str):
            continue
        if isinstance(stmt, ast.Import) and [a.name for a in stmt.names] == ["sys"]:
            continue
        if isinstance(stmt, ast.Raise) and stmt.exc is not None \
                and "SystemExit" in ast.unparse(stmt.exc):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) \
                and ast.unparse(stmt.value.func) == "sys.exit":
            return True
        return False
    return False


def _parse(path: Path) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # other files' bad escapes
            return ast.parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None  # unreadable or not valid Python: cannot be imported either


class NoImportTimeWritesTests(unittest.TestCase):
    def test_root_scripts_were_found(self) -> None:
        self.assertGreater(len(list(ROOT.glob("*.py"))), 50)

    def test_root_scripts_do_not_write_on_import(self) -> None:
        offenders = []
        for path in sorted(ROOT.glob("*.py")):
            if path.name in ALLOWED:
                continue
            mod = _parse(path)
            if mod is None:
                continue
            hits = import_time_writes(mod)
            if hits and not is_retired(mod):
                offenders.append(f"{path.name}: " + ", ".join(f"line {n} {c}" for n, c in hits[:3]))
        self.assertEqual(offenders, [], "\n" + "\n".join(offenders))


class DetectorTests(unittest.TestCase):
    """The detector itself, on small synthetic modules."""

    def _hits(self, src: str):
        return import_time_writes(ast.parse(src))

    def test_top_level_write_is_caught(self) -> None:
        self.assertTrue(self._hits("import requests\nrequests.post('u')\n"))

    def test_write_inside_a_loop_is_caught(self) -> None:
        self.assertTrue(self._hits("for s in []:\n    svc.mutate_campaigns(ops=s)\n"))

    def test_call_to_a_local_writer_is_caught(self) -> None:
        src = "def push(x):\n    requests.patch(x)\npush(1)\n"
        self.assertTrue(self._hits(src))

    def test_main_guarded_and_function_writes_are_fine(self) -> None:
        src = ("def push(x):\n    requests.patch(x)\n"
               "if __name__ == '__main__':\n    push(1)\n")
        self.assertEqual(self._hits(src), [])

    def test_sys_path_insert_is_not_a_write(self) -> None:
        self.assertEqual(self._hits("import sys\nsys.path.insert(0, 'x')\n"), [])

    def test_guard_forms(self) -> None:
        self.assertTrue(is_retired(ast.parse('"""doc"""\nraise SystemExit("no")\nx()\n')))
        self.assertTrue(is_retired(ast.parse('import sys\nsys.exit("no")\n')))
        self.assertFalse(is_retired(ast.parse('import os\nraise SystemExit("late")\n')))


if __name__ == "__main__":
    unittest.main()
