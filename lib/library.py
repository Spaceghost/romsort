"""Own a LaunchBox library independently of its import trees (Linux)."""

import collections
import ctypes
import errno
import fcntl
import filecmp
import html
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape


def fail(message):
    raise ValueError(str(message))


def walk(folder):
    with os.scandir(folder) as entries:
        for e in entries:
            p = Path(e.path)
            if e.is_dir(follow_symlinks=False):
                yield p, True
                yield from walk(p)
            elif e.is_file(follow_symlinks=False):
                yield p, False
            else:
                fail(f"unsupported file type: {p}")


def identity(p):
    s = p.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def noreplace(src, dst):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dst))


def import_file(src, dst):
    if dst.exists():
        if not os.path.samefile(src, dst) and not filecmp.cmp(src, dst, shallow=False):
            fail(f"preservation path is occupied: {dst}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError as e:
        if e.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK}:
            raise
        with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
            tmp = Path(f.name)
        try:
            shutil.copy2(src, tmp)
            if not filecmp.cmp(src, tmp, shallow=False):
                fail(f"copy verification failed: {src}")
            noreplace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)


def audit_sources(db, root, roots):
    mapped = dict(
        db.execute(
            "SELECT source,path FROM origins JOIN files ON files.id=origins.file"
        )
    )
    n = 0
    for source in roots:
        for p, directory in walk(source):
            if directory:
                continue
            rel = mapped.pop(str(p), None)
            if rel is None:
                fail(f"source added during migration: {p}")
            dest = root / rel
            if not p.samefile(dest) and not filecmp.cmp(p, dest, shallow=False):
                fail(f"library file differs from source: {p} -> {dest}")
            n += 1
    if mapped:
        fail(f"missing source during verification: {next(iter(mapped))}")
    print(f"Verified library contents for all {n} source paths.", flush=True)


def adopt(db, root, roots):
    split = roots.index("--roots")
    required, roots = (
        roots[:split],
        [Path(r).resolve(strict=True) for r in roots[split + 1 :]],
    )
    for item in required:
        path = Path(item).resolve()
        if path.exists() and not any(path.is_relative_to(r) for r in roots):
            fail(f"source roots omit configured input: {path}")
    if not roots or len({p.name.casefold() for p in roots}) != len(roots):
        fail("adopt requires complete source directories with distinct names")
    for p in roots:
        if not p.is_dir() or root.is_relative_to(p) or p.is_relative_to(root):
            fail(f"overlapping library and source: {p}")
        if any(p != q and p.is_relative_to(q) for q in roots):
            fail(f"overlapping sources: {p}")
    if not (root / "Games").is_dir() or not (root / "Data").is_dir():
        fail("adopt needs an existing LaunchBox library with Games and Data")
    signature = json.dumps(sorted(map(str, roots)))
    db.execute(
        "CREATE TABLE IF NOT EXISTS migration (roots TEXT NOT NULL, ready INTEGER NOT NULL)"
    )
    previous = db.execute("SELECT roots,ready FROM migration").fetchone()
    if previous:
        if previous == (signature, 1):
            audit_sources(db, root, roots)
            verify(db, root)
            return
        if previous != (signature, 0):
            fail("already adopted, or interrupted adoption had different roots")
    else:
        db.execute("INSERT INTO migration VALUES (?,0)", (signature,))
    db.commit()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS origins (source TEXT PRIMARY KEY, file INTEGER REFERENCES files);
        CREATE TABLE IF NOT EXISTS missing (doc TEXT, value TEXT, count INTEGER, PRIMARY KEY(doc,value));
        CREATE TABLE IF NOT EXISTS pending (old TEXT PRIMARY KEY, new TEXT UNIQUE, identity TEXT);
        CREATE TABLE IF NOT EXISTS edits (path TEXT PRIMARY KEY, before BLOB, after BLOB);
    """)
    db.execute("BEGIN")
    by_inode = {}
    for p, directory in walk(root):
        if directory or is_catalog(p, root):
            continue
        row = db.execute(
            "INSERT INTO files(path) VALUES (?)", (str(p.relative_to(root)),)
        )
        by_inode.setdefault(identity(p), row.lastrowid)
    n = added = 0
    for source in roots:
        print("Importing", source, flush=True)
        for p, directory in walk(source):
            dest = root / "Unsorted" / source.name / p.relative_to(source)
            if directory:
                if not any(p.iterdir()):
                    dest.mkdir(parents=True, exist_ok=True)
                continue
            before = identity(p)
            entry = by_inode.get(before)
            if entry is None:
                import_file(p, dest)
                if before != identity(p):
                    fail(f"source changed during adoption: {p}")
                rel = str(dest.relative_to(root))
                db.execute("INSERT OR IGNORE INTO files(path) VALUES (?)", (rel,))
                entry = db.execute(
                    "SELECT id FROM files WHERE path=?", (rel,)
                ).fetchone()[0]
                by_inode[before] = entry
                added += 1
            db.execute("INSERT INTO origins VALUES (?,?)", (str(p), entry))
            n += 1
    audit_sources(db, root, roots)
    for (doc, value), count in missing_refs(root).items():
        db.execute("INSERT INTO missing VALUES (?,?,?)", (doc, value, count))
    verify(db, root)
    db.execute("UPDATE migration SET ready=1")
    db.commit()
    print(f"Adopted {n} source files; preserved {added} additional file paths.")


def is_catalog(p, root):
    name = ".romsort-library.sqlite3"
    return p.parent == root and p.name in {
        name,
        name + "-journal",
        name + "-wal",
        name + "-shm",
    }


tag = re.compile(r"<([\w]+)>([^<>]*)</\1>")


def path_key(value):
    return html.unescape(value).replace("\\", "/").removeprefix("./").casefold()


def documents(root):
    for p in (root / "Data").rglob("*"):
        if p.suffix.lower() == ".xml" and p.is_file():
            yield p, p.read_bytes()


def missing_refs(root):
    existing = {str(p.relative_to(root)).casefold() for p, _ in walk(root)}
    missing = collections.Counter()
    for p, data in documents(root):
        ElementTree.fromstring(data)
        for t, value in tag.findall(data.decode("utf-8-sig")):
            if (
                t.endswith(("Path", "Folder"))
                and value
                and value not in ("true", "false")
                and path_key(value) not in existing
            ):
                missing[str(p.relative_to(root)), value] += 1
    return missing


def verify(db, root):
    count = 0
    for (rel,) in db.execute("SELECT path FROM files"):
        if not (root / rel).is_file():
            fail(f"missing library file: {rel}")
        count += 1
    allowed = collections.Counter(
        {(d, v): n for d, v, n in db.execute("SELECT * FROM missing")}
    )
    unresolved = missing_refs(root)
    new = unresolved - allowed
    if new:
        fail(f"new unresolved LaunchBox reference: {next(iter(new))}")
    summary = f"check PASSED: {count} catalogued files present; {sum(unresolved.values())} baseline unresolved path values"
    print(summary, flush=True)
    write_document(Path(state) / "check.txt", (summary + "\n").encode())


def write_document(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(
                f.fileno(),
                stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644,
            )
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink()
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def finish_renames(db, root):
    rows = db.execute("SELECT old,new,identity FROM pending").fetchall()
    if not rows:
        return
    for old, new, saved in rows:
        a, b = root / old, root / new
        expected = tuple(json.loads(saved))
        if a.exists():
            if identity(a) != expected:
                fail(f"rename source changed: {a}")
            noreplace(a, b)
        if identity(b) != expected:
            fail(f"rename target changed: {b}")
    for path, before, after in db.execute("SELECT * FROM edits"):
        p = root / path
        current = p.read_bytes()
        if current == before:
            write_document(p, after)
        elif current != after:
            fail(f"LaunchBox XML changed during rename: {p}")
    with db:
        for old, new, _ in rows:
            db.execute("UPDATE files SET path=? WHERE path=?", (new, old))
        verify(db, root)
        db.execute("DELETE FROM edits")
        db.execute("DELETE FROM pending")


def reserve_renames(db, root, moves, expected=None):
    if not moves:
        return
    by_path = {old.casefold(): new for old, new in moves}
    with db:
        for old, new in moves:
            if expected and identity(root / old) != expected[old]:
                fail(f"game changed after matching: {old}")
            if not db.execute("SELECT 1 FROM files WHERE path=?", (old,)).fetchone():
                db.execute("INSERT INTO files(path) VALUES (?)", (old,))
            db.execute(
                "INSERT INTO pending VALUES (?,?,?)",
                (old, new, json.dumps(identity(root / old))),
            )
        for p, before in documents(root):

            def replace(m):
                t, raw = m.groups()
                new = by_path.get(path_key(raw))
                if not t.endswith(("Path", "Folder")) or new is None:
                    return m[0]
                return "<" + t + ">" + escape(new.replace("/", "\\")) + "</" + t + ">"

            after = tag.sub(replace, before.decode("utf-8")).encode("utf-8")
            if after != before:
                ElementTree.fromstring(after)
                db.execute(
                    "INSERT INTO edits VALUES (?,?,?)",
                    (str(p.relative_to(root)), before, after),
                )
    finish_renames(db, root)


def protected_paths(root, areas):
    """Find dependent names in playlists, cue sheets, and checksum lists."""
    protected = set()
    for p, directory in (item for area in areas for item in walk(root / area)):
        if directory or p.suffix.lower() not in {
            ".cue",
            ".m3u",
            ".m3u8",
            ".gdi",
            ".sfv",
        }:
            continue
        for line in p.read_bytes().decode("utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if line.upper().startswith("FILE "):
                m = re.match(r'FILE\s+(?:"([^"]+)"|(.+?))\s+\S+$', line, re.IGNORECASE)
                line = (m[1] or m[2]) if m else ""
            elif p.suffix.lower() == ".sfv":
                line = line.rpartition(" ")[0]
            elif p.suffix.lower() == ".gdi":
                m = re.match(
                    r'\d+\s+\d+\s+\d+\s+\d+\s+(?:"([^"]+)"|(.+?))\s+\d+$', line
                )
                line = (m[1] or m[2]) if m else ""
            if line and not line.startswith(("#", ";")):
                protected.add(
                    os.path.normpath(str(p.parent / line.replace("\\", "/"))).casefold()
                )
    return protected


def select_moves(root, proposals):
    reserved = set()
    siblings = {}
    areas = {Path(old).parts[0] for old, _ in proposals if Path(old).parts}
    if not areas.issubset({"Games", "Unsorted"}):
        fail("only Games and Unsorted files can be renamed")
    protected = protected_paths(root, areas)
    moves, held = [], []

    def directory_names(folder):
        if folder not in siblings:
            stems = collections.defaultdict(list)
            for sibling in folder.iterdir():
                stems[sibling.stem.casefold()].append(sibling)
            siblings[folder] = stems
        return siblings[folder]

    for old, requested in proposals:
        p = root / old
        target = root / requested if "/" in requested else p.parent / requested
        name = target.name
        if (
            Path(old).is_absolute()
            or Path(requested).is_absolute()
            or ".." in Path(old).parts
            or not p.is_relative_to(root)
            or not target.is_relative_to(root)
            or ".." in target.parts
            or target.relative_to(root).parts[:1] not in [("Games",), ("Unsorted",)]
            or not name
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or name.endswith((" ", "."))
            or p.suffix.lower() != target.suffix.lower()
        ):
            fail(f"invalid game rename: {old!r} -> {requested!r}")
        if p.resolve(strict=True) != p or not p.is_file():
            fail(f"invalid game file: {p}")
        if (
            target.parent.resolve(strict=True) != target.parent
            or not target.parent.is_dir()
        ):
            fail(f"invalid destination folder: {target.parent}")
        if p == target:
            continue
        if p.stat().st_dev != target.parent.stat().st_dev:
            fail(f"destination is on another filesystem: {target}")
        if len(os.fsencode(name)) > os.pathconf(target.parent, "PC_NAME_MAX"):
            fail(f"filename is too long: {name}")
        nearby = directory_names(p.parent)
        occupants = directory_names(target.parent)[target.stem.casefold()]
        clash = any(q != p and q.name.casefold() == name.casefold() for q in occupants)
        sidecar = any(q != p for q in nearby[p.stem.casefold()])
        if clash or str(target).casefold() in reserved:
            reason = "name occupied"
        elif (
            str(p).casefold() in protected or sidecar or any(q != p for q in occupants)
        ):
            reason = "companion file"
        else:
            moves.append((old, str(target.relative_to(root))))
            reserved.add(str(target).casefold())
            continue
        held.append((old, name, reason))
    return moves, held


if __name__ == "__main__":
    command, out, state, cfg, lua, *args = sys.argv[1:]
    library = Path(out).resolve(strict=True)
    catalog = library / ".romsort-library.sqlite3"
    try:
        if not catalog.exists() and command != "adopt":
            fail("missing standalone catalog")
        lock_path = Path(state) / "lock"
        with lock_path.open("a") as lock:
            try:
                inherited = os.path.samestat(os.fstat(9), os.fstat(lock.fileno()))
            except OSError:
                inherited = False
            lock_fd = os.dup(9 if inherited else lock.fileno())
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with sqlite3.connect(catalog) as db:
            if command == "adopt":
                adopt(db, library, args)
            else:
                if db.execute("SELECT ready FROM migration").fetchone() != (1,):
                    fail("incomplete adoption; repeat adopt with the original roots")
                finish_renames(db, library)
                if command == "check":
                    verify(db, library)
                elif command in ("plan", "build", "rename"):
                    unmatched = []
                    expected = {}
                    if command == "rename":
                        if len(args) != 2:
                            fail(
                                "rename needs a library-relative path and a new name or library-relative destination"
                            )
                        proposals = [tuple(args)]
                    else:
                        result = subprocess.run(
                            [
                                lua,
                                str(Path(__file__).with_name("library-plan.lua")),
                                cfg,
                            ],
                            stdout=subprocess.PIPE,
                            check=True,
                        )
                        proposals = []
                        for row in result.stdout.splitlines():
                            action, old, name, *stamp = os.fsdecode(row).split("\t")
                            if action == "rename":
                                ino, size, mtime = stamp
                                seconds, _, fraction = mtime.partition(".")
                                ns = int(seconds) * 10**9 + int(
                                    fraction[:9].ljust(9, "0")
                                )
                                if identity(library / old)[1:] != (
                                    int(ino),
                                    int(size),
                                    ns,
                                ):
                                    fail(f"game changed after matching: {old}")
                                expected[old] = (
                                    os.stat(library / old).st_dev,
                                    int(ino),
                                    int(size),
                                    ns,
                                )
                                proposals.append((old, name))
                            else:
                                unmatched.append((old, name, action))
                    moves, held = select_moves(library, proposals)
                    if command == "rename" and held:
                        fail(held[0])
                    report = Path(state) / "canonical-plan.tsv"
                    with tempfile.NamedTemporaryFile(dir=state, delete=False) as f:
                        for old, new in moves:
                            f.write(os.fsencode(f"rename\t{old}\t{new}\n"))
                        for old, name, why in held + unmatched:
                            f.write(os.fsencode(f"{why}\t{old}\t{name}\n"))
                    os.replace(f.name, report)
                    summary = f"{len(moves)} renames; {len(held)} held; {len(unmatched)} unmatched. {report}"
                    print(summary, flush=True)
                    write_document(
                        Path(state) / "report.txt",
                        ("Standalone library\n" + summary + "\n").encode(),
                    )
                    if command != "plan":
                        verify(db, library)
                        reserve_renames(db, library, moves, expected)
                else:
                    fail(f"unknown command: {command}")
    except (
        ValueError,
        OSError,
        sqlite3.Error,
        subprocess.CalledProcessError,
        ElementTree.ParseError,
    ) as e:
        sys.exit(f"romsort: {e}")
