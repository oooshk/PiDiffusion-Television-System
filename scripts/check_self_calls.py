"""Catch the failure mode that py_compile cannot: a call to a name that does not exist.

Tonight's agent B shipped `self._live_teletext_specs(...)` without ever writing the
method; it compiled fine and would have raised AttributeError on air.

Two checks, both cheap:
  1. static — every `self.<name>(...)` call resolves to a real method/attribute
     of the enclosing class;
  2. runtime — the module actually imports, and (with --attrs) every self-call
     resolves against the real class object, which catches anything inherited or
     set up dynamically that the static pass would misjudge.

An earlier draft also tried to flag unbound globals, but it could not see closures,
`except ... as e`, or comprehension scopes and drowned the real signal in ~190 false
positives. Removed: a check nobody can trust is worse than no check.

Usage:  python3 check_names.py [--attrs] direct_playout.py [more.py ...]
Exit status 1 if anything is unresolved, so it can gate a deploy.
"""
import ast
import importlib
import sys
from pathlib import Path


def unresolved_self_calls(path):
    """(class, attr, lineno) for every self.X(...) with no matching definition."""
    tree = ast.parse(Path(path).read_text(), filename=path)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        defined = {n.name for n in ast.walk(node)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        # self.X = ... defines X too (anything assigned in __init__ and friends).
        for n in ast.walk(node):
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) \
                    and isinstance(n.value, ast.Name) and n.value.id == "self":
                defined.add(n.attr)
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and isinstance(n.func.value, ast.Name) \
                    and n.func.value.id == "self" and n.func.attr not in defined:
                yield node.name, n.func.attr, n.lineno


def main(argv):
    check_attrs = "--attrs" in argv
    paths = [a for a in argv if not a.startswith("--")] or ["direct_playout.py"]
    sys.path.insert(0, str(Path.cwd()))
    bad = 0

    for path in paths:
        for cls, attr, lineno in unresolved_self_calls(path):
            print(f"UNRESOLVED  {path}:{lineno}  {cls}.self.{attr}(...) "
                  f"— no method or attribute of that name")
            bad += 1

    for path in paths:
        name = Path(path).stem
        try:
            mod = importlib.import_module(name)
        except Exception as e:  # noqa: BLE001
            print(f"IMPORT FAIL {name}: {type(e).__name__}: {e}")
            bad += 1
            continue
        print(f"IMPORT OK   {name}")
        if not check_attrs:
            continue
        # Runtime cross-check: resolve each self-call against the real class.
        tree = ast.parse(Path(path).read_text(), filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            cls_obj = getattr(mod, node.name, None)
            if cls_obj is None:
                continue
            calls = {n.func.attr for n in ast.walk(node)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                     and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"}
            assigned = {n.attr for n in ast.walk(node)
                        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
                        and isinstance(n.value, ast.Name) and n.value.id == "self"}
            for attr in sorted(calls - assigned):
                if not hasattr(cls_obj, attr):
                    print(f"NO ATTR     {name}.{node.name}.{attr} — called but not on the class")
                    bad += 1

    print(f"\n{'FAIL' if bad else 'PASS'} — {bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
