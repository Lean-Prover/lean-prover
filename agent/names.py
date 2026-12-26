"""Finds lemmas that exist: for a goal, and for a name that is not quite right.

Models know the naming scheme of Mathlib but not the names of the version at
hand, so they often cite lemmas that were renamed or never existed. Lean lists
everything the imports of a file bring, with what each theorem says and what its
proof cites. For a goal, those come first that say something similar, and those
that the proofs of similar theorems cite; for a wrong name, the closest ones that
exist.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import sqlite3
import string
from array import array
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from . import leantool

# How Mathlib spells symbols in names.
_SYMBOLS = {
    "≤": "le", "<": "lt", "≥": "le", ">": "lt", "≠": "ne", "+": "add", "*": "mul", "•": "smul", "-": "sub",
    "/": "div", "^": "pow", "⁻¹": "inv", "∣": "dvd", "%": "mod", "∑": "sum", "∏": "prod", "∈": "mem", "∉": "mem",
    "⊆": "subset", "∩": "inter", "∪": "union", "∅": "empty", "∘": "comp", "√": "sqrt", "|": "abs", "‖": "norm",
    "∧": "and", "∨": "or", "¬": "not", "↔": "iff", "∃": "exists", "⌊": "floor", "⌈": "ceil", "!": "factorial",
    "≡": "modeq", "∫": "integral", "φ": "totient", "^ 2": "sq", "=": "eq",
}
_NUMBERS = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four"}
# Words that alone do not tell what a goal is about.
_PLAIN = {"eq", "ne", "le", "lt", "add", "sub", "mul", "div", "pow", "sq", "and", "or", "not", "iff", "exists", *_NUMBERS.values()}
# What Lean adds by itself, and names from the implementation of tactics.
_NOT_A_LEMMA = re.compile(
    r"(?:^|\.)(?:inst[A-Z_].*|noConfusion(?:Type)?|casesOn|recOn|brecOn|binductionOn|below|ibelow|congr_simp|h?congr_\d+|"
    r"sizeOf_spec|injEq|inj|ctorIdx|toCtorIdx|ctorElim(?:Type)?|eq_def|eq_\d+|parenthesizer|formatter|match_\d+.*)$"
    r"|^(?:Lean|Lake|Aesop|Qq|Plausible|ProofWidgets|Mathlib\.(?:Tactic|Meta|Util)|Batteries\.(?:Tactic|Util))\.")
_UNKNOWN_RE = re.compile(
    r"[Uu]nknown (?:identifier|constant)(?: name)? [`'‘](?P<a>[^`’\s]+?)[`'’](?=[\s,.;:]|$)"
    r"|environment does not contain [`'‘](?P<b>[^`’\s]+?)[`'’](?=[\s,.;:]|$)")
_UNIVERSES_RE = re.compile(r"\.\{[^{}]*\}")
_IMPORT_RE = re.compile(r"^\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)", re.MULTILINE)
KEEP = 2             # indexes per project: with the packages it uses now, and with those before
RAREST = 10          # constants of a goal to look for, the rarest first
READ = 50_000        # lemmas to read for that, after the three rarest: `=` alone is in 100,000
CLOSEST = 400        # lemmas to compare in detail
SIMILAR = 60         # theorems whose proofs tell what a proof of this one could cite
# How much each sign counts that a proof will cite a lemma: it says something similar, its
# name is similar, it is in the same file, many proofs cite it (as a logarithm), and proofs
# of similar theorems do. Fitted on 900 theorems of Mathlib. For 500 others, the first 32
# had 62% of the lemmas in the proof; by what the lemmas say alone, 34%.
SAID, CALLED, NEAR, CITED, CITED_THERE = 2.6, 3.0, 1.3, 0.44, 1.6
_MARKS = "".join(c for c in string.punctuation if c != '"').replace("'", "''")
# The two searchable tables keep no copy of their text. `kept` has it for modules that
# can change, because their rows cannot be deleted without it.
_TABLES = (
    "TABLE IF NOT EXISTS modules (id INTEGER PRIMARY KEY, name TEXT, state TEXT)",
    # How many proofs cite a lemma, where it stands, and which lemmas its own proof cites (their ids).
    ("TABLE IF NOT EXISTS lemmas (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, module INTEGER, cited INTEGER DEFAULT 0, "
     "first INTEGER, last INTEGER)"),
    "TABLE IF NOT EXISTS proofs (id INTEGER PRIMARY KEY, cites BLOB)",
    "TABLE IF NOT EXISTS kept (id INTEGER PRIMARY KEY, named TEXT, said TEXT)",
    "VIRTUAL TABLE IF NOT EXISTS names USING fts5(words, content = '')",
    f"VIRTUAL TABLE IF NOT EXISTS statements USING fts5(words, content = '', tokenize = \"ascii tokenchars '{_MARKS}'\")",
    "VIRTUAL TABLE IF NOT EXISTS vocabulary USING fts5vocab(statements, row)",
    "VIRTUAL TABLE IF NOT EXISTS name_vocabulary USING fts5vocab(names, row)",
)

Parts = Sequence[Sequence[str]]        # the constants in what a statement says, and in what it assumes


@dataclass(frozen=True, slots=True)
class Stated:
    """A theorem that a file states itself, so no index has it."""

    name: str
    stop: int                          # the byte after it
    parts: Parts
    cites: tuple[str, ...]

    @classmethod
    def read(cls, rows: Iterable[Sequence[str]]) -> list[Stated]:
        """From the answer of Lean to a scan."""
        return [cls(name, int(stop), (says.split(), given.split()), tuple(cites.split()))
                for name, stop, says, given, cites in rows if not _NOT_A_LEMMA.search(name)]


def words(name: str) -> list[str]:
    """`Nat.succ_le_iff` and `Nat.succLeIff` both give nat, succ, le, iff."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.findall(r"[a-z0-9]+", spaced.lower())


def _named(text: str) -> list[str]:
    """Words of the identifiers in a statement, without variables."""
    return [w for ident in re.findall(r"[A-Za-z][\w.']*", text) for w in words(ident) if len(w) > 2]


def goal_words(goal: str) -> tuple[list[str], list[str]]:
    """What a lemma about this goal could have in its name: from what is to be
    proved, and from the hypotheses."""
    context, _, target = goal.rpartition("⊢")
    target = re.sub(r"\{[^{}|]*\|", "{", target)            # {x | ...} is no absolute value
    said = [*_named(target), *(word for symbol, word in _SYMBOLS.items() if symbol in target)]
    if len(said) < 3:
        said += [_NUMBERS[n] for n in re.findall(r"(?<![\w.])[0-4](?![\w.])", target)]
    given = [w for line in context.splitlines() if " : " in line and "✝" not in line for w in _named(line.partition(" : ")[2])]
    return list(dict.fromkeys(said)), [w for w in dict.fromkeys(given) if w not in said and w not in ("nat", "int", "real")]


def _counted(parts: Parts) -> list[str]:
    """The constants of a statement as search words. When one appears again it
    counts as a new word, so that a sum of four squares is not just any sum."""
    out = []
    for mark, found in zip(("", ":"), parts, strict=False):          # said, assumed
        seen: Counter[str] = Counter()
        for name in found:
            seen[name] += 1
            if seen[name] <= 6:
                out.append(f"{mark}{name.lower()}" + (f"#{seen[name]}" if seen[name] > 1 else ""))
    return out


def unknown_names(errors: str) -> list[str]:
    """Names Lean did not know, in the order of its messages."""
    return list(dict.fromkeys(m["a"] or m["b"] for m in _UNKNOWN_RE.finditer(errors)))


def _forget(db: sqlite3.Connection, module: str) -> None:
    """Take a module out, with everything it has."""
    rows = db.execute("SELECT kept.* FROM kept JOIN lemmas USING (id) JOIN modules ON modules.id = lemmas.module "
                      "WHERE modules.name = ?", (module,)).fetchall()
    for number, named, said in rows:
        db.execute("INSERT INTO names (names, rowid, words) VALUES ('delete', ?, ?)", (number, named))
        db.execute("INSERT INTO statements (statements, rowid, words) VALUES ('delete', ?, ?)", (number, said))
        for table in ("kept", "proofs", "lemmas"):
            db.execute(f"DELETE FROM {table} WHERE id = ?", (number,))
    db.execute("DELETE FROM modules WHERE name = ?", (module,))


class Names:
    """Everything a file can cite, searchable by names and by statements."""

    def __init__(self, path: Path, modules: Iterable[str] | None = None) -> None:
        self.path = path
        visible = None if modules is None else set(modules)
        hidden = [str(i) for i, name, _ in self._rows("SELECT * FROM modules") if visible is not None and name not in visible]
        self._visible = f"lemmas.module NOT IN ({', '.join(hidden)})" if hidden else "TRUE"
        self._numbers: dict[str, int | None] = {}       # lemmas that the file at hand cites
        self._last: tuple = None, None                   # the last answer of `_similar`

    @classmethod
    def build(cls, listing: Iterable[str], path: Path, states: Mapping[str, str] | None = None) -> Names:
        """Add a listing to the index at `path`, which may be new.

        Each line has a name and, for theorems, the constants in what it says and in
        what it assumes, what its proof cites, and its lines. A line `> Module` tells where the ones
        after it come from. `states` has the modules that can change, and how they are now."""
        states = states or {}
        mentioned: dict[str, int] = {}               # lemmas that proofs cite, by a number for now
        proofs: list[tuple[int, array]] = []
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode = OFF")
            db.execute("PRAGMA synchronous = OFF")
            for table in _TABLES:
                db.execute(f"CREATE {table}")
            db.execute("BEGIN")
            module, changes = 0, False
            for line in listing:
                if line.startswith("> "):
                    _forget(db, line[2:])
                    changes = line[2:] in states
                    module = db.execute("INSERT INTO modules (name, state) VALUES (?, ?)", (line[2:], states.get(line[2:], ""))).lastrowid
                    continue
                name, *parts = line.split("\t")
                if not name or _NOT_A_LEMMA.search(name):
                    continue
                named, said = " ".join(words(name)), " ".join(_counted([p.split() for p in parts[:2]]))
                first, last = parts[3].split() if len(parts) > 3 and parts[3] else (None, None)
                number = db.execute("INSERT INTO lemmas (name, module, first, last) VALUES (?, ?, ?, ?)", (name, module, first, last)).lastrowid
                db.execute("INSERT INTO names (rowid, words) VALUES (?, ?)", (number, named))
                db.execute("INSERT INTO statements (rowid, words) VALUES (?, ?)", (number, said))
                if changes:
                    db.execute("INSERT INTO kept VALUES (?, ?, ?)", (number, named, said))
                if len(parts) > 2 and parts[2]:
                    proofs.append((number, array("I", [mentioned.setdefault(c, len(mentioned)) for c in parts[2].split()])))
            numbers = dict(db.execute("SELECT name, id FROM lemmas")) if proofs else {}
            place = [numbers.get(name) for name in mentioned]
            cited: Counter[int] = Counter()
            for number, those in proofs:
                own = array("I", [i for m in those if (i := place[m]) is not None])
                cited.update(own)
                db.execute("INSERT INTO proofs VALUES (?, ?)", (number, own.tobytes()))
            db.executemany("UPDATE lemmas SET cited = cited + ? WHERE id = ?", ((n, i) for i, n in cited.items()))
            db.execute("COMMIT")
        return cls(path)

    def _rows(self, query: str, *values: object) -> list[tuple]:
        try:
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as db:
                return db.execute(query, values).fetchall()
        except sqlite3.Error:                 # no index yet
            return []

    def _ask(self, table: str, more: str, *values: object) -> list[str]:
        return [name for name, in self._rows(f"SELECT lemmas.name FROM {table} JOIN lemmas ON lemmas.id = {table}.rowid "
                                             f"WHERE {table} MATCH ? AND {self._visible} {more}", *values)]

    def lacking(self, modules: Iterable[str], states: Mapping[str, str]) -> list[str]:
        """Those of the modules that are not in the index as they are now."""
        have = {name: state for _, name, state in self._rows("SELECT * FROM modules")}
        return [m for m in modules if have.get(m) != states.get(m, "")]

    def origins(self, names: Sequence[str]) -> dict[str, dict]:
        """Declaration locations in this file's imported modules only."""
        if not names:
            return {}
        placeholders = ", ".join("?" for _ in names)
        rows = self._rows("SELECT lemmas.name, modules.name, first, last FROM lemmas "
                          "JOIN modules ON modules.id = lemmas.module "
                          f"WHERE {self._visible} AND lemmas.name IN ({placeholders})", *names)
        return {name: {"module": module, "first_line": first, "last_line": last} for name, module, first, last in rows}

    def missing_imports(self, name: str) -> list[str]:
        """Exact-name hints for standard library modules seen in other imports.

        Remain local to this project's index. Exclude project and arbitrary
        package declarations outside the requested file's visible scope.
        """
        if not re.fullmatch(r"[\w'.]+", name):
            return []
        rows = self._rows("SELECT DISTINCT modules.name FROM lemmas JOIN modules ON modules.id = lemmas.module "
                          f"WHERE NOT ({self._visible}) AND lemmas.name = ? ORDER BY modules.name", name)
        return [m for m, in rows if re.fullmatch(r"(?:Init|Std|Mathlib)(?:\.[\w']+)+", m)][:8]

    def __contains__(self, name: str) -> bool:
        wanted = " AND ".join(words(name))
        return bool(wanted) and bool(self._ask("names", "AND lemmas.name = ? LIMIT 1", wanted, name))

    def search(self, wanted: Iterable[str], limit: int = 5) -> list[str]:
        """Names that share the most telling words with `wanted` and say little else."""
        wanted = list(dict.fromkeys(wanted))
        if not wanted:
            return []
        found = self._ask("names", "ORDER BY bm25(names) LIMIT 60", " OR ".join(wanted))
        have = set(wanted)
        ranked = sorted(range(len(found)), key=lambda i: (
            i + 6 * len(set(words(found[i])) - have) - 6 * len(set(words(found[i])) & have), len(found[i])))
        return [found[i] for i in ranked[:limit]]

    def about(self, goal: str, limit: int = 8, parts: Parts | None = None, name: str = "", above: Sequence[Stated] = ()) -> list[str]:
        """Lemmas for a goal, the most likely first. It helps to know what it is built
        from, how the theorem is called, and what stands above it in its file."""
        likely = self.likely(parts, limit, name, above) if parts else []
        # What a goal says tells more than the names it suggests: those only add a few.
        return list(dict.fromkeys([*likely[:limit - 2], *self._named_like(goal, limit), *likely]))[:limit]

    def likely(self, parts: Parts, limit: int = 8, name: str = "", above: Sequence[Stated] = ()) -> list[str]:
        """What a proof of this statement could cite, the most likely first."""
        said, called, similar = self._similar(parts, name, above)
        signs = Counter({i: SAID * s for i, s in said.items()})
        for i, s in called.items():
            signs[i] += CALLED * s
        # Proofs of similar theorems: the more similar, the more they count.
        there: Counter[int] = Counter()
        cites = self._cited_by([i for i, _ in similar], above)
        for i, s in similar:
            for other in cites.get(i, ()):
                there[other] += (s / similar[0][1]) ** 2
        for i, s in there.items():
            signs[i] += CITED_THERE * math.log1p(s)
        found = self._rows(f"SELECT id, name, cited FROM lemmas WHERE id IN ({', '.join(str(i) for i in signs if i >= 0)}) AND {self._visible}")
        ranked = [(signs[i] + CITED * math.log1p(cited), name) for i, name, cited in found]
        ranked += [(signs[-1 - k] + NEAR, t.name) for k, t in enumerate(above)]
        return [name for _, name in sorted(ranked, key=lambda r: -r[0])[:limit]]

    def related(self, parts: Parts, limit: int, name: str = "", above: Sequence[Stated] = ()) -> list[tuple[str, str, int, int]]:
        """The theorems of other files that are most like this one: name, module, first and last line."""
        ids = [i for i, _ in self._similar(parts, name, above)[2] if i >= 0][:limit]
        rows = self._rows("SELECT lemmas.id, lemmas.name, modules.name, first, last FROM lemmas JOIN modules ON modules.id = lemmas.module "
                          f"WHERE lemmas.id IN ({', '.join(map(str, ids))})")
        found = {i: row for i, *row in rows}
        return [tuple(found[i]) for i in ids if i in found]

    def _similar(self, parts: Parts, name: str, above: Sequence[Stated]) -> tuple[dict[int, float], dict[int, float], list[tuple[int, float]]]:
        """How well theorems match what this one says, how well what it is called, and the
        most similar ones on both counts."""
        key = (repr(parts), name, len(above))
        if self._last[0] != key:
            said = self._matches("statements", "vocabulary", _counted(parts), [_counted(t.parts) for t in above])
            called = self._matches("names", "name_vocabulary", words(name), [words(t.name) for t in above])
            both = Counter({i: said.get(i, 0) + called.get(i, 0) / 2 for i in {**said, **called}})
            self._last = key, (said, called, both.most_common(SIMILAR))
        return self._last[1]

    def _matches(self, table: str, vocabulary: str, wanted: Sequence[str], above: Sequence[Sequence[str]]) -> dict[int, float]:
        """How well lemmas match some words, as a share of the best: by id, or by -1, -2, …
        for the ones above. This is BM25, as SQLite has it."""
        wanted = list(dict.fromkeys(wanted))
        known = dict(self._rows(f"SELECT term, doc FROM {vocabulary} WHERE term IN ({', '.join('?' * len(wanted))})", *wanted))
        rare: list[str] = []
        read = 0
        for w in sorted(wanted, key=lambda w: known.get(w, 0)):
            read += known.get(w, 0)
            if len(rare) >= RAREST or (len(rare) >= 3 and read > READ):
                break
            rare.append(w)
        asked = " OR ".join('"' + w.replace('"', '""') + '"' for w in rare if w in known)
        found = dict(self._rows(f"SELECT lemmas.id, -bm25({table}) FROM {table} JOIN lemmas ON lemmas.id = {table}.rowid "
                                f"WHERE {table} MATCH ? AND {self._visible} ORDER BY bm25({table}) LIMIT {CLOSEST}", asked)) if asked else {}
        if above:
            count, usual = self._sizes[table]
            for k, have in enumerate(above):
                shared = sum(max(1e-6, math.log((count - known.get(w, 0) + 0.5) / (known.get(w, 0) + 0.5))) for w in rare if w in have)
                if shared:
                    found[-1 - k] = shared * 2.2 / (1.3 + 0.9 * len(have) / usual)
        best = max(found.values(), default=0) or 1
        return {i: s / best for i, s in found.items()}

    @cached_property
    def _sizes(self) -> dict[str, tuple[int, float]]:
        """How many lemmas there are, and how many words they have on average."""
        (count,), = self._rows("SELECT count(*) FROM lemmas") or [(0,)]
        return {table: (count, ((self._rows(f"SELECT sum(cnt) FROM {vocabulary}") or [(0,)])[0][0] or 1) / max(count, 1))
                for table, vocabulary in (("statements", "vocabulary"), ("names", "name_vocabulary"))}

    def _cited_by(self, those: Sequence[int], above: Sequence[Stated]) -> dict[int, Sequence[int]]:
        """What the proofs of some lemmas cite."""
        rows = self._rows(f"SELECT id, cites FROM proofs WHERE id IN ({', '.join(str(i) for i in those if i >= 0)})")
        cites: dict[int, Sequence[int]] = {i: array("I", blob) for i, blob in rows}
        if above and any(i < 0 for i in those):
            own = {t.name: -1 - k for k, t in enumerate(above)}
            named = {name for t in above for name in t.cites if name not in own}
            if new := named - self._numbers.keys():
                self._numbers.update(dict.fromkeys(new))
                self._numbers.update(self._rows(f"SELECT name, id FROM lemmas WHERE name IN ({', '.join('?' * len(new))})", *new))
            for i in those:
                if i < 0:
                    numbers = (own.get(name, self._numbers.get(name)) for name in above[-1 - i].cites)
                    cites[i] = [n for n in numbers if n is not None]
        return cites

    def _named_like(self, goal: str, limit: int) -> list[str]:
        """Lemmas whose names consist of words for what is in the goal.

        For plain arithmetic a name says little: tactics are better there."""
        said, given = goal_words(goal)
        if _PLAIN.issuperset([*said, *given]):
            limit = min(limit, 3 * (len(said) > 2))
        first = self.search([*said, *given], limit) if given else []
        second = self.search(said, limit)
        mixed = [name for pair in zip(first, second, strict=False) for name in pair]
        return list(dict.fromkeys([*mixed, *first, *second]))[:limit]


def load(project: leantool.Project, setup: dict, workdir: Path, text: str, timeout: float) -> Names:
    """What a file with these imports can cite.

    One index serves all files of a project. It grows by the modules that a file
    is the first to import, and a module of the project itself is listed again
    when it has changed."""
    source, listing, partial = (workdir / name for name in ("Names.lean", "names.txt", "names.db"))
    source.write_text(text, encoding="utf-8")
    request = {"command": "names", "file": str(source), "options": setup["options"]}
    modules = leantool.call(project, request, workdir, timeout)["modules"]
    states = project.states(modules)
    store = project.root / ".lake" / "prover"
    path = store / f"lemmas-{hashlib.sha256(f'3 {project.lean} {project.manifest()}'.encode()).hexdigest()[:16]}.db"
    if Names(path).lacking(modules, states):
        with leantool.file_lock(store / "names.lock"):
            if lacking := Names(path).lacking(modules, states):        # nobody else was faster
                # What proofs cite is only shown to files that are no `module`.
                if re.search(r"^module\b", text, re.MULTILINE):
                    source.write_text("\n".join(f"import {m}" for m in _IMPORT_RE.findall(text)) + "\n", encoding="utf-8")
                leantool.call(project, {**request, "modules": lacking, "out": str(listing)}, workdir, timeout)
                if path.exists():
                    shutil.copyfile(path, partial)
                with listing.open(encoding="utf-8") as fh:
                    Names.build((line.rstrip("\n") for line in fh), partial, states)
                partial.replace(path)
                for old in sorted(store.glob("lemmas-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)[KEEP:]:
                    with suppress(OSError):
                        old.unlink()
    return Names(path, modules)


def signatures(project: leantool.Project, setup: dict, workdir: Path, text: str, wanted: list[str],
               timeout: float, name: str = "names") -> dict[str, str]:
    """`name binders : statement` for each of the names, as Lean prints it."""
    source = workdir / "Names.lean"
    source.write_text(text, encoding="utf-8")
    found = leantool.call(project, {"command": "signatures", "file": str(source), "name": name, "options": setup["options"],
                                    "names": wanted}, workdir, timeout)["signatures"]
    return {name: _UNIVERSES_RE.sub("", " ".join(shown.split()), count=1) for name, shown in found.items()}
