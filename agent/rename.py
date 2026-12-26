"""Preview an indexed theorem rename in a built Lake project."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from . import mcp, queue_review, refactor
from .operations import digest


def _ranges(index: Path, module: str, owner: str, name: str):
    """Read Lean 4.33's Ilean v5 format. Only constant references have a module and name."""
    data = json.loads(index.read_bytes())
    if (not isinstance(data, dict) or data.get("version") != 5 or data.get("module") != module
            or not isinstance(data.get("references"), dict)):
        raise ValueError(f"unsupported Lean reference index for {module}")
    matches = []
    for key, info in data["references"].items():
        ref = json.loads(key)
        if not isinstance(ref, dict) or not ref:
            raise ValueError("invalid Lean reference key")
        if ref.get("c") == {"m": owner, "n": name}:
            matches.append(info)
    if not matches and module != owner:
        return []
    if len(matches) != 1 or not isinstance(matches[0], dict):
        raise ValueError(f"expected one indexed declaration of {name} in {owner}")
    info = matches[0]
    definition, uses = info.get("definition"), info.get("usages")
    if (definition is not None) != (module == owner) or not isinstance(uses, list):
        raise ValueError(f"invalid reference entry for {name}")
    ranges = set()
    for row in ([definition] if module == owner else []) + uses:
        if (not isinstance(row, list) or len(row) < 4 or any(type(n) is not int or n < 0 for n in row[:4])
                or row[0] != row[2]):
            raise ValueError(f"invalid reference range for {name}")
        ranges.add(tuple(row[:4]))
    return sorted(ranges)


@dataclass(frozen=True)
class Rename:
    declaration: str
    new_name: str
    owner: str = ""

    @property
    def short(self):
        return self.declaration.split(".")[-1]

    @property
    def target(self):
        return self.declaration.removesuffix(self.short) + self.new_name

    def propose(self, project, entry, setup, folder, workspace):
        module = setup["name"]
        args = {"path": str(entry.path), "action": "rename_project",
                "declaration": self.declaration, "new_name": self.new_name}
        if mcp._acl_denies("refactor", args, workspace):
            raise ValueError(f"refactoring {module} was denied")
        # Regenerate references from the reviewed bytes, even if Lake saved an index.
        source, plan, index = folder / "Original.lean", folder / "original.setup.json", folder / "Original.ilean"
        source.write_bytes(entry.original.encode())
        plan.write_text(json.dumps(setup), encoding="utf8")
        code, stdout, stderr = project.run(
            [f"--root={folder}", f"--setup={plan}", "-i", str(index), str(source)], 300)
        if code or not index.is_file():
            raise ValueError(f"could not index {module}: {(stderr or stdout)[-2000:]}")
        ranges = _ranges(index, module, self.owner, self.declaration)
        if not ranges:
            return entry
        candidate = refactor.rename_edits(entry.original, ranges, self.short, self.new_name)
        patch = {"path": str(entry.path), "source": candidate}
        if issue := mcp._validate_args("review_patch", patch):
            raise ValueError(issue)
        if mcp._acl_denies("review_patch", patch, workspace):
            raise ValueError(f"patch review for {module} was denied")
        return replace(entry, source=candidate)

    def adjust_spec(self, module, spec):
        if module != self.owner:
            return
        old = spec.constants.get(self.declaration)
        if not old or old["kind"] != "theorem" or old["line"] is None:
            raise ValueError("expected a named theorem or lemma")
        if self.target in spec.constants:
            raise ValueError(f"{self.target} already exists")
        # Only this key may change. Leave types, axioms and every other declaration intact.
        spec.constants[self.target] = {**spec.constants.pop(self.declaration), "name": self.target}

    def validate(self, entry, module, index):
        # A same-typed local can capture an unqualified reference and still pass kernel replay.
        ranges = _ranges(index, module, self.owner, self.target)
        if refactor.rename_edits(entry.source, ranges, self.new_name, self.short) != entry.original:
            raise ValueError(f"rename changed reference resolution in {module}")


def prepare(args, workspace, progress=lambda _: None, stop=lambda: False):
    if set(args) - {"path", "action", "declaration", "new_name", "base_sha256"}:
        raise ValueError("unexpected arguments for project rename")
    old, new = args.get("declaration"), args.get("new_name")
    if not isinstance(old, str) or not re.fullmatch(refactor._NAME, old):
        raise ValueError("expected the fully qualified theorem name")
    if (not isinstance(new, str) or not re.fullmatch(refactor._IDENT, new)
            or new in {"_", old.split(".")[-1]}):
        raise ValueError("expected a new simple identifier")
    path = queue_review._path(args["path"], workspace)
    if mcp._acl_denies("refactor", {**args, "path": str(path)}, workspace):
        raise ValueError("permission denied for refactor")
    base = args.get("base_sha256", digest(path.read_bytes().decode()))
    data = {"tasks": [{"path": str(path), "path_sha256": base}]}
    review = queue_review.verify(data, workspace=workspace, dependents=True, allow_unchanged=True,
                                 rename=Rename(old, new), progress=progress, stop=stop)
    changes = sorted((f["path"], f["sha256"]) for f in review.result["files"])
    revision = digest(json.dumps([old, new, review.build_revision, review.result["receipt"], changes], sort_keys=True))
    review.result.update(action="rename_project", declaration=old, new_name=new, revision=revision)
    return review


def command(args):
    try:
        request = {"action": "rename_project", "path": args.path,
                   "declaration": args.declaration, "new_name": args.new_name}
        review = prepare(request, Path.cwd())
        if args.apply is not None:
            if args.apply != review.result["revision"]:
                raise ValueError("rename revision does not match, preview the project again")
            review.apply()
    except (ValueError, OSError) as exc:
        if not args.json:
            raise
        result = exc.result() if isinstance(exc, queue_review.Rejected) else {"ok": False, "written": False, "error": str(exc)}
        print(json.dumps(result))
        return 1
    if args.json:
        print(json.dumps(review.result))
    else:
        print(queue_review.render(review.result))
        print("Applied" if review.result["written"] else
              f"Preview only. To apply, repeat this command with --apply {review.result['revision']}")
    return 0
