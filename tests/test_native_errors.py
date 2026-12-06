#!/usr/bin/env python3
"""Refusals the native entry words itself, proven with the python entry out of
reach. The bytes of each ported refusal are pinned by the golden replay
(tests/test_golden.py); this suite pins what the goldens cannot see: that
python was never started, what the metrics row says, and the edges around the
hand-off itself.

A  `read` arity. `vv read` with no operand, or with more than three, is
   answered natively with python's own line and exit 1.
B  Arity for every command the native dispatcher serves, from one operand
   table: the count python reports, the hint (an unquoted TEXT or VALUE, a
   `--section` given to `append`, a malformed `set` KEY) and the runnable next
   step with the caller's own operands quoted into their slots.
G  A global flag (`--vault`, `--limit`) on the command line: python validates
   those before arity, so the native entry hands the call off instead.
M  The row a native refusal logs: exit code and kind, timed from process
   start, with none of the fields python records on success only.
U  An argument that is not valid UTF-8 is handed to python byte for byte
   instead of crashing the binary.
P  The post-stdin `patch` hand-off finds python the way every other hand-off
   does (VV_PYTHON, VV_PY_ENTRY) and says so when it cannot.
"""
import json, os, re, shlex, shutil, stat, subprocess, sys, tempfile, atexit, hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
VV = os.path.join(REPO, "src", "vv.py")
VRUST = os.path.join(REPO, "vrust", "target", "release", "vrust")
sys.path.insert(0, os.path.join(HERE, "golden"))
import fixture                      # noqa: E402

_TMP = []
def mkdtemp(prefix):
    d = os.path.realpath(tempfile.mkdtemp(prefix=prefix)); _TMP.append(d); return d
atexit.register(lambda: [shutil.rmtree(d, True) for d in _TMP])

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(detail)[:300]}]" if detail and not cond else ""))
    if not cond: fails.append(name)

if not os.path.exists(VRUST):
    print("FAIL vrust/target/release/vrust is not built")
    sys.exit(1)

# A python entry that proves it was started: it appends what it was handed
# (each argument's bytes, and a hash of its stdin) to a file.
MARKED = os.path.join(mkdtemp("vv-nerr-entry-"), "entry.py")
with open(MARKED, "w") as f:
    f.write("import hashlib, json, os, sys\n"
            "rec = {'argv': [os.fsencode(a).hex() for a in sys.argv[1:]],\n"
            "       'stdin': hashlib.sha256(sys.stdin.buffer.read()).hexdigest()}\n"
            "open(os.environ['VV_NERR_MARK'], 'a').write(json.dumps(rec) + '\\n')\n"
            "sys.stderr.write('HANDOFF\\n'); sys.exit(42)\n")

class Box:
    def __init__(self, metrics=False):
        self.base = mkdtemp("vv-nerr-")
        self.vault = os.path.join(self.base, "vault")
        fixture.build(self.vault)
        self.home = os.path.join(self.base, "home")
        os.makedirs(os.path.join(self.home, ".claude", "metrics"))
        self.mark = os.path.join(self.base, "started")
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home, "TZ": "UTC",
                    "VV_VAULT": self.vault, "VV_INDEX_ROOT": os.path.join(self.base, "index"),
                    "VV_PY_ENTRY": MARKED, "VV_NERR_MARK": self.mark}
        if not metrics:
            self.env["VV_NO_METRICS"] = "1"

    def run(self, argv, stdin=b"", entry=None, **env):
        e = dict(self.env, **env)
        r = subprocess.run((entry or [VRUST]) + argv, input=stdin, capture_output=True, env=e, timeout=120, cwd=self.base)
        return r.returncode, r.stdout, r.stderr

    def started(self):
        return os.path.exists(self.mark)

    def handed(self):
        """What each python start received: [(argv as bytes, stdin sha256)]."""
        if not self.started():
            return []
        return [([bytes.fromhex(a) for a in r["argv"]], r["stdin"]) for r in map(json.loads, open(self.mark))]

    def rows(self):
        p = os.path.join(self.home, ".claude", "metrics", "vv.jsonl")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []


def oracle(box, argv):
    e = dict(box.env, VV_ENGINE="python", VV_NO_METRICS="1")
    r = subprocess.run([sys.executable, VV] + argv, capture_output=True, env=e, timeout=120, cwd=box.base)
    return r.returncode, r.stdout, r.stderr

# ---- A: read arity, python unreachable ----
for label, argv in (("no operand", ["read"]),
                    ("four operands", ["read", "Hub.md", "a", "b", "c"]),
                    ("a quoted operand", ["read", "it's a note", "b", "c", "d"]),
                    ("an empty operand", ["read", "", "b", "c", "d"]),
                    ("a control character", ["read", "x\x01y", "b", "c", "d"]),
                    ("the separator in an operand", ["read", "a \u2014 next: b", "x", "y", "z"]),
                    ("a non-ASCII operand", ["read", "Caf\u00e9", "b", "c", "d"]),
                    ("a flag-shaped operand", ["read", "--weird", "b", "c", "d"])):
    b = Box()
    got = b.run(argv)
    check(f"A1[{label}] the native entry answers without starting python", not b.started() and got[0] == 1, got)
    check(f"A2[{label}] with python's own bytes", got == oracle(b, argv), (got, oracle(b, argv)))

b = Box()
got = b.run(["read", "Hub.md", "H2"])
check("A3 (control) a well-formed read is still served", got[0] == 0 and not b.started(), got)
b = Box()
got = b.run(["read", "Hub.md", "H1", "H2"])
check("A4 (stage 1d) a three-operand read selector refusal is answered natively with python's bytes",
      not b.started() and got == oracle(b, ["read", "Hub.md", "H1", "H2"]), got)

# ---- B: arity across the table, differentially ----
# Every command, every operand count from 0 to 5, several operand shapes. The
# python engine decides what the answer is; when its answer is the arity
# refusal the native entry must give the same bytes without starting python,
# and otherwise must hand the call off untouched.
SHAPES = {
    "plain": ["Hub.md", "H2", "x", "y", "z"],
    "spaced": ["Area/Solo.md", "two words", "it's", "a b", "c"],
    "flags": ["Hub.md", "--section", "H2", "--k", "-x"],
    "bullet": ["Hub.md", "- item", "text", "more", "words"],
    "bad-key": ["Area/Solo.md", "a=b", "c", "d", "e"],
    "odd": ["x\x01y", "", "a \u2014 next: b", "caf\u00e9", "$(id)"],
    "dash-first": ["--weird", "Hub.md", "x", "y", "z"],
}
COMMANDS = ("outline read show head resolve search patch append appendsec prepend daily-append set unset "
            "links backlinks orphans deadends board tags props").split()
import threading
_local = threading.local()
WRITERS = {"patch", "append", "appendsec", "prepend", "daily-append", "set", "unset"}

def one_arity_case(job):
    """Run one argv through the oracle and the native entry and classify the
    pair. Each worker keeps one fixture copy per engine and replaces it only
    after a call that could have written: building a vault per case is the
    slow part of this loop."""
    cmd, shape, n, argv = job
    if not hasattr(_local, "a"):
        _local.a, _local.b = Box(), Box()
    a, b = _local.a, _local.b
    if os.path.exists(b.mark):
        os.remove(b.mark)
    want = oracle(a, argv)
    got = b.run(argv)
    started = b.started()
    # the boundary check's own wording; `append` with three operands is
    # refused later, by the command, with a line that looks alike
    is_arity = bool(re.match(rf"usage: {cmd} takes [0-9+-]+ positional args, got {n}\b",
                             want[2].decode("utf-8", "replace"))) and not (cmd == "append" and n == 3)
    if cmd in WRITERS and not is_arity:
        del _local.a, _local.b            # a write may have landed: start clean next time
    return cmd, shape, n, is_arity, want, got, started

jobs = [(cmd, shape, n, [cmd] + pool[:n])
        for cmd in COMMANDS for shape, pool in SHAPES.items() for n in range(0, 6)
        # numeric-flag refusals have their own suite
        if not (cmd == "search" and any(a in ("--k", "--w") for a in pool[:n]))]
import concurrent.futures
tried = refused = others = 0
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool_:
    for cmd, shape, n, is_arity, want, got, started in pool_.map(one_arity_case, jobs):
        if is_arity:
            tried += 1
            ok = got == want and not started
            refused += ok
            if not ok:
                check(f"B1[{cmd} {shape} {n}] the native entry gives python's arity refusal itself", False, (got, want))
        else:
            others += 1
            if re.match(rb"usage: \S+ takes [0-9+-]+ positional args", got[2]) and not (
                cmd == "append" and n == 3 and got == want
            ):
                check(f"B1x[{cmd} {shape} {n}] no native arity refusal where python gives none", False, (got, want))
check(f"B1 every arity refusal python gives ({tried}) is answered natively with the same bytes", refused == tried and tried >= 150,
      (refused, tried))
check(f"B1b no native arity refusal where python gives none ({others} other calls checked)",
      others >= 100 and not any(f.startswith("B1x") for f in fails), others)
for cmd, argv in (("tags", ["tags", "a", "b", "c"]), ("search", ["search"]), ("show", ["show", "Hub.md", "x", "y"])):
    b = Box()
    got = b.run(argv)
    check(f"B2[{cmd}] (control) a count python accepts is not turned into an arity refusal",
          b"takes" not in got[2], got)
b = Box()
got = b.run(["--limit", "3", "outline"])
check("B3 with a global flag the arity refusal is python's", b.started() and got[0] == 42, got)
b = Box()
got = b.run(["search"])
check("B4 a search with no query is python's usage line, given natively",
      got == oracle(b, ["search"]) and not b.started() and got[2].startswith(b"usage: search needs a query"), (got, oracle(b, ["search"])))
b = Box()
got = b.run(["--limit", "3", "search"])
check("B5 with a global flag that refusal is python's too", b.started() and got[0] == 42, got)
# the whole route, with the real python reachable: whichever entry is used and
# whoever delegates to whom, an empty query ends in python's usage line
for label, argv in (("bare", ["search"]), ("--files", ["search", "--files"]), ("--k", ["search", "--k", "3"]),
                    ("--limit", ["--limit", "3", "search"])):
    b = Box()
    want = oracle(b, argv)
    got = b.run(argv, VV_PY_ENTRY=VV)
    check(f"B6[{label}] an empty query through the native entry is python's answer", got == want, (got, want))
    got = b.run(argv, entry=[sys.executable, VV])
    check(f"B7[{label}] and through the python launcher with the scanner built", got == want, (got, want))

# ---- R: resolver refusals, differentially ----
# A vault with the shapes a reference can fail on: duplicate basenames,
# duplicate ids, names that need quoting or escaping, symlinks that leave the
# vault (typed, found by name, found by id, through a directory), dangling and
# looping links, and, in the "locked" variant, directories that cannot be
# listed. Python decides the answer; an `escape:`, `ambiguous:` or
# `refused: cannot prove` answer must come from the native entry itself with
# the same bytes and the same files, whatever else the native entry answers
# without python must match too, and a call it hands off must reach python
# with nothing printed and nothing written.
R_LOCKED = ("Locked", "Zed", os.path.join("Deep", "a", "Shut"), "Zz")

def r_extend(box, locked):
    vault = box.vault
    outside = os.path.join(box.base, "outside")
    os.makedirs(outside)
    with open(os.path.join(outside, "secret.md"), "w") as f_:
        f_.write("# secret\n\n## S\n\nx\n")
    def w(rel_, txt="# t\n\n## S\n\nbody\n"):
        os.makedirs(os.path.dirname(os.path.join(vault, rel_)), exist_ok=True)
        with open(os.path.join(vault, rel_), "w") as f_:
            f_.write(txt)
    for d in ("Many", "Many1", "Many2", "Many3", "Many4", "Many5"):
        w(d + "/Dupe.md")
        w(d + "/606 - n.md")
    for n in ("alpha one", "alpha two", "alpha three", "alphabet"):
        w(f"Sub/{n}.md")
    w("Two/aa1.md"); w("Two/aa2.md")                       # two names contain `aa`: python ranks by similarity
    w("Three/bb1.md"); w("Three/bb2.md"); w("Three/bb3.md")  # three contain `bb`: it does not
    w("Ord/xo.md"); w("Ord-/xo.md")                        # `Ord-/` sorts before `Ord/` as a string, after it as a path
    w("Ord/007 - x.md"); w("Ord-/007 - x.md")
    for n in ("gamma1", "gamma22", "gamma333", "gamma4444"):
        w(f"Sug/{n}.md")
    os.symlink("missing.md", os.path.join(vault, "Sug", "gamm0.md"))     # shortest name containing `gamm`, and not a note
    for n in ("zq\u00e9\u00e9", "zqxyz", "zqxyzw", "zqxyzwv"):            # ranked by characters, not bytes
        w(f"Sug/{n}.md")
    for n in ("ctq\x01a", "ctq\x01b", "ctq\x01c"):                       # a control character in a suggestion
        w(f"Sug/{n}.md")
    w(".hidden/Solo.md"); w(".obsidian/Solo.md")                        # never walked: `Solo` stays unique
    w("Dbl.md.md")                                                      # `Dbl.md` is not also tried as `Dbl.md.md`
    w("Nas/\u00dcber.md")                                               # reachable only by name, and not ASCII
    w("Kel/\u212a1.md"); w("Kel2/k1.md")                                # the Kelvin sign folds to `k`: `k1` names both
    w("Sub/it's.md"); w("Sub2/it's.md")
    w("Ctl/new\nline.md"); w("Ctl2/new\nline.md")
    w("Sep/a — next: b.md"); w("Sep2/a — next: b.md")
    w("Ids/777 - one.md"); w("Ids/888 - a.md"); w("Ids2/888 - b.md")
    w("#555.md"); w("Ids/556 - hash.md"); w("557.md")
    os.symlink("missing.md", os.path.join(vault, "Ids", "777 - gone.md"))  # not a note: 777 stays unique
    secret = os.path.join(outside, "secret.md")
    os.symlink(secret, os.path.join(vault, "Esc.md"))
    os.symlink(secret, os.path.join(vault, "Sub", "EscName.md"))
    os.symlink(secret, os.path.join(vault, "Ids", "444 - esc.md"))
    os.symlink(outside, os.path.join(vault, "OutDir"))
    os.symlink("/nonexistent/zzz.md", os.path.join(vault, "Dangling.md"))
    os.symlink("missing.md", os.path.join(vault, "Sub", "Gone.md"))   # dangling, and inside the vault
    os.symlink("Loop.md", os.path.join(vault, "Loop.md"))
    os.symlink("Hub.md", os.path.join(vault, "InLink.md"))
    os.symlink("Area", os.path.join(vault, "AreaLink"))
    os.symlink("Area", os.path.join(vault, "DirNote.md"))
    if locked:
        w("Locked/in/x.md")
        for d in R_LOCKED:
            os.makedirs(os.path.join(vault, d), exist_ok=True)

def r_lock(box):
    for d in R_LOCKED:
        os.chmod(os.path.join(box.vault, d), 0)

def r_unlock(box):
    for d in R_LOCKED:
        if os.path.isdir(os.path.join(box.vault, d)):
            os.chmod(os.path.join(box.vault, d), 0o755)

def r_snapshot(box):
    """Every file and link under the box's vault and its outside directory."""
    out = {}
    for top in (box.vault, os.path.join(box.base, "outside")):
        for d, ds, fs in os.walk(top):
            for n in ds + fs:
                p_ = os.path.join(d, n)
                key = os.path.relpath(p_, box.base)
                if os.path.islink(p_):
                    out[key] = ("link", os.readlink(p_).replace(box.base, "<BOX>"))
                elif os.path.isfile(p_):
                    out[key] = open(p_, "rb").read()
    return out

def r_run(box, argv, engine, stdin=b"new body\n"):
    if engine == "python":
        e = dict(box.env, VV_ENGINE="python", VV_NO_METRICS="1")
        r = subprocess.run([sys.executable, VV] + argv, input=stdin, capture_output=True, env=e, timeout=120, cwd=box.base)
        out_ = (r.returncode, r.stdout, r.stderr)
    else:
        out_ = box.run(argv, stdin=stdin)
    return tuple(x.replace(box.base.encode(), b"<BOX>") if isinstance(x, bytes) else x for x in out_)

R_REFS = ["k1", "\u00fcber", "gamm", "zq", "ctq", "Nope/gamm", "Dbl.md", "./Hub", "Hub", "hub", "Twin", "twin.md", "Dupe", "Solo", "nope", "Nope/zzz", "alpha", "alph", "aa", "bb", "xo", "it's", "new\nline",
          "a — next: b", "777", "#777", "888", "#888", "007", "#007", "606", "#555", "#556", "557", "#557", "#557.md", "0", "#",
          "#x", "１２３", "101", "202", "303", "#303", "444", "#444", "Esc", "Esc.md", "EscName", "OutDir/secret",
          "OutDir/nope", "../x", "../outside/secret.md", "../vault/Hub.md", "/etc/hosts", "/etc/nope", "Dangling", "Dangling.md",
          "Gone", "Loop", "InLink", "AreaLink/Solo", "AreaLink/../Hub", "DirNote", "", ".", "..", "Area", "Area/../Hub",
          "Area/../../x", "Hub.md/x", "Locked/in/x", "Zed", "x\x01y"]
R_CMDS = {"resolve": lambda r: ["resolve", r], "outline": lambda r: ["outline", r], "head": lambda r: ["head", r],
          "read": lambda r: ["read", r, "H1"], "show": lambda r: ["show", r], "links": lambda r: ["links", r],
          "backlinks": lambda r: ["backlinks", r], "set": lambda r: ["set", r, "k", "v"], "unset": lambda r: ["unset", r, "k"],
          "append": lambda r: ["append", r, "txt"], "appendsec": lambda r: ["appendsec", r, "H1", "txt"],
          "patch": lambda r: ["patch", r, "H1", "deadbeef"]}

def one_resolver_case(job):
    locked, cmd, ref = job
    argv = R_CMDS[cmd](ref)
    res = []
    for engine in ("python", "native"):
        b_ = Box()
        r_extend(b_, locked)
        before = r_snapshot(b_)
        if locked:
            r_lock(b_)
        try:
            out_ = r_run(b_, argv, engine)
        finally:
            if locked:
                r_unlock(b_)
        res.append((out_, r_snapshot(b_), b_.started(), before))
    return locked, cmd, ref, res

r_jobs = ([(False, c, r) for c in ("resolve", "set") for r in R_REFS]
          + [(False, c, R_REFS[i]) for n, c in enumerate(c for c in R_CMDS if c not in ("resolve", "set"))
             for i in range(n % 5, len(R_REFS), 5)]
          + [(True, c, r) for c in ("resolve", "set", "patch") for r in R_REFS[::3]]
          + [(True, "set", "nope")]
          + [(True, c, r) for c in R_CMDS if c not in ("resolve", "set", "patch")
             for r in ("Solo", "twin.md", "nope", "888", "Hub", "Esc")])
r_jobs = list(dict.fromkeys(r_jobs))
r_kinds = {}
r_warned = [0, 0]
r_served = {}
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool_:
    for locked, cmd, ref, ((want, want_files, _, _), (got, got_files, started, before)) in pool_.map(one_resolver_case, r_jobs):
        err_ = want[2].decode("utf-8", "replace")
        kind = err_.split(":")[0] if want[0] else "ok"
        if kind == "refused" and "cannot prove" not in err_:
            kind = "refused-other"
        label = f"{'locked ' if locked else ''}{cmd} {ref!r}"
        r_kinds.setdefault(kind, [0, 0])[1 if started else 0] += 1
        r_served[(locked, cmd, ref)] = (not started, want)
        if want[2].startswith(b"warning:"):
            r_warned[1 if started else 0] += 1
        if started:
            # a bare name outside ASCII, or one that collides with a name that
            # only folds to it, is matched by python (R7c, R7d)
            if kind == "escape" or (kind in ("ambiguous", "refused") and ref.isascii() and ref != "k1"):
                check(f"R1x[{label}] the native entry words python's {kind}: refusal itself", False, (got, want))
            if got != (42, b"", b"HANDOFF\n") or got_files != before:
                check(f"R8x[{label}] a hand-off prints nothing and writes nothing first", False, got)
        elif (got, got_files) != (want, want_files):
            check(f"R2x[{label}] what the native entry answers without python is python's answer", False, (got, want))
check("R1 every escape:, ambiguous: and cannot-prove refusal python gives is answered natively "
      f"({ {k: v[0] for k, v in r_kinds.items()} })",
      not any(f.startswith("R1x") for f in fails)
      and all(r_kinds.get(k, [0, 0])[0] >= n for k, n in (("escape", 20), ("ambiguous", 15), ("refused", 10))), r_kinds)
check("R2 and every native answer equals python's, bytes and files", not any(f.startswith("R2x") for f in fails), r_kinds)
native_, want_ = r_served[(False, "resolve", "bb")]
check("R3 a not-found with three names containing the miss is answered natively",
      native_ and want_[2] == b"not-found: no note matches 'bb'\ndid you mean: bb1 | bb2 | bb3\n", want_)
native_, want_ = r_served[(False, "resolve", "aa")]
check("R3b with two, native difflib ranks the rest by similarity without python",
      native_ and want_[2].startswith(b"not-found: no note matches 'aa'\ndid you mean: aa1 | aa2"), want_)
for ref_, sugg_ in (("gamm", b"gamma1 | gamma22 | gamma333"), ("Nope/gamm", b"gamma1 | gamma22 | gamma333"),
                    ("zq", "zq\u00e9\u00e9 | zqxyz | zqxyzw".encode()), ("ctq", b"ctq\\x01a | ctq\\x01b | ctq\\x01c")):
    native_, want_ = r_served[(False, "resolve", ref_)]
    check(f"R3c[{ref_}] suggestions skip a dangling link, rank by characters, use the last path part, and are escaped",
          native_ and want_[2].endswith(b"\ndid you mean: " + sugg_ + b"\n"), want_)
native_, want_ = r_served[(False, "resolve", "Dbl.md")]
check("R3d a reference ending .md is not also tried with a second .md", want_[0] == 1, want_)
check("R4 (control) references that resolve are still served natively", r_kinds.get("ok", [0, 0])[0] >= 20, r_kinds)
check("R5 a read over a directory that cannot be listed is still python's (it warns and answers)",
      r_warned[0] == 0 and r_warned[1] >= 3, r_warned)
check("R6 a name, an id and the #id spelling each resolve without python",
      all(r_served[(False, "resolve", r)][0] and r_served[(False, "resolve", r)][1][0] == 0
          for r in ("Solo", "777", "#777", "#557", "#555")), [r_served[(False, "resolve", r)] for r in ("Solo", "#777")])
native_, want_ = r_served[(False, "resolve", "xo")]
check("R7 an ambiguous list is in python's order (path strings, not path components)",
      native_ and want_[2].startswith(b"ambiguous: Ord-/xo.md | Ord/xo.md"), want_)
native_, want_ = r_served[(True, "set", "nope")]
check("R7b a write refusal names the first three unreadable directories in python's order",
      native_ and want_[2].count(b", ") == 2 and b"unreadable: " in want_[2], want_)
native_, want_ = r_served[(False, "resolve", "\u00fcber")]
check("R7c a bare name outside ASCII is matched by python, whose case folding is the reference",
      not native_ and want_[0] == 0, want_)
native_, want_ = r_served[(False, "resolve", "k1")]
check("R7d an ASCII name that collides with one that only folds to it is python's ambiguity",
      not native_ and want_[2].startswith(b"ambiguous: "), want_)
check("R8 a hand-off prints nothing and writes nothing first", not any(f.startswith("R8x") for f in fails))
# the vault root itself cannot be listed
outs = []
for engine in ("python", "native"):
    b = Box()
    os.chmod(b.vault, 0)
    try:
        outs.append((r_run(b, ["set", "nope", "k", "v"], engine), b.started()))
    finally:
        os.chmod(b.vault, 0o755)
check("R11 a write when the vault root cannot be listed is python's refusal, given natively",
      outs[0][0] == outs[1][0] and not outs[1][1] and b"unreadable: . " in outs[0][0][2], outs)
# the metrics row of a refusal reached through a name
b = Box(metrics=True)
r_extend(b, False)
got = b.run(["resolve", "EscName"])
row = (b.rows() or [{}])[-1]
check("R12 a walk-found escape logs the kind and that the note was addressed by name",
      got[0] == 1 and (row.get("op"), row.get("exit"), row.get("kind"), row.get("ref")) == ("resolve", 1, "escape", "name"), row)
# a patch that succeeds, through a reference only the walk can resolve
shas = []
for engine in ("python", "native"):
    b = Box()
    r_extend(b, False)
    sha = r_run(b, ["read", "#777", "H1"], "python")[1].rsplit(b"--sha8:", 1)[-1].strip().decode()
    out_ = r_run(b, ["patch", "#777", "H1", sha], engine, stdin=b"# t\n\nreplaced\n")
    shas.append((out_, r_snapshot(b), b.started()))
check("R9 a patch through an #id reference succeeds natively with python's bytes and files",
      shas[0][:2] == shas[1][:2] and shas[0][0][0] == 0 and not shas[1][2], shas[1][0])
# the journal gate still comes first, for a vault named in another case
b = Box()
r_extend(b, False)
shout = os.path.join(os.path.dirname(b.vault), "VAULT")
if os.path.isdir(shout):                       # a case-insensitive volume: the same directory, spelled differently
    import hashlib
    jroot = os.path.join(b.base, "journals")
    os.makedirs(os.path.join(jroot, hashlib.sha256(os.path.realpath(shout).encode()).hexdigest()[:12], "pending"))
    e = dict(VV_VAULT=shout, VV_JOURNAL_ROOT=jroot)
    r = subprocess.run([sys.executable, VV, "patch", "../x", "H1", "deadbeef"], input=b"x", capture_output=True,
                       env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", **e), timeout=120, cwd=b.base)
    got = b.run(["patch", "../x", "H1", "deadbeef"], stdin=b"x", **e)
    check("R10 a pending journal is found under python's key for the vault as spelled, before any resolver refusal",
          r.returncode == 4 and not b.started() and got == (4, b"", r.stderr), (r.returncode, r.stderr, got))
else:
    print("PASS R10 (skipped: this volume is case-sensitive, the two keys cannot differ)")

# ---- W: a malformed global flag never reaches a native command ----
# `--vault` with no value used to stay in the operand list, so
# `append NOTE --vault` appended the literal text; an odd `--limit` value was
# read natively where python refuses it. Both now reach python untouched.
def w_box():
    """A box with a note where each misread vault would look for one: the
    default vault (an empty value), a directory named `~` in the working
    directory, and the directory `link/../notes` names when the link is
    followed before the `..` is applied. A native write lands in one of them."""
    b_ = Box()
    os.makedirs(os.path.join(b_.base, "real", "sub"))
    os.symlink(os.path.join(b_.base, "real", "sub"), os.path.join(b_.base, "lnk"))
    b_.decoys = [os.path.join(top, "Area", "Solo.md") for top in (
        os.path.join(b_.home, "Documents", "Obsidian Vault"), os.path.join(b_.base, "~"),
        os.path.join(b_.base, "real", "notes"))]
    for d in b_.decoys:
        os.makedirs(os.path.dirname(d))
        with open(d, "w") as f_:
            f_.write("decoy\n")
    return b_

for label, argv in (("--vault with no value", ["append", "Area/Solo.md", "--vault"]),
                    ("--limit +1", ["--limit", "+1", "append", "Area/Solo.md", "x"]),
                    ("--limit with no value", ["append", "Area/Solo.md", "x", "--limit"]),
                    ("--limit 0", ["--limit", "0", "set", "Area/Solo.md", "k", "v"]),
                    ("--limit past 64 bits", ["--limit", "18446744073709551616", "append", "Area/Solo.md", "x"]),
                    ("--limit non-ASCII digit", ["--limit", "\u0663", "append", "Area/Solo.md", "x"]),
                    ("--limit zero-padded past python's digit limit", ["--limit", "0" * 4400 + "1", "append", "Area/Solo.md", "x"]),
                    ("--limit 19 digits", ["--limit", "1" * 19, "append", "Area/Solo.md", "x"]),
                    ("--vault empty", ["--vault", "", "append", "Area/Solo.md", "x"]),
                    ("--vault tilde", ["--vault", "~", "append", "Area/Solo.md", "x"]),
                    ("--vault tilde-slash", ["--vault", "~/nowhere-vv-test", "append", "Area/Solo.md", "x"]),
                    ("--vault not a directory", ["--vault", "/nonexistent-vv-vault", "tags"]),
                    ("--vault a file", ["--vault", "Hub.md", "tags"]),
                    # python normalises to a directory that does not exist; followed as
                    # written it exists, and a native `tags` there answers an empty success
                    ("--vault through a link and ..", ["--vault", "{base}/lnk/../notes", "tags"])):
    b = w_box()
    argv = [a.replace("{base}", b.base) for a in argv]
    before = open(os.path.join(b.vault, "Area", "Solo.md"), "rb").read()
    got = b.run(argv)
    check(f"W1[{label}] the call is handed to python with its argv intact, nothing written",
          got[0] == 42 and [a for a, _ in b.handed()] == [[x.encode() for x in argv]]
          and open(os.path.join(b.vault, "Area", "Solo.md"), "rb").read() == before
          and all(open(d).read() == "decoy\n" for d in b.decoys), (got, b.handed()))
    argv = [a.replace(b.base, "{base}") for a in argv]
    b = w_box()
    argv = [a.replace("{base}", b.base) for a in argv]
    want = oracle(b, argv)
    got = b.run(argv, VV_PY_ENTRY=VV)
    check(f"W2[{label}] and the caller gets python's answer", got == want, (got, want))
b = Box()
got = b.run(["--limit", "2", "orphans"])
check("W3 (control) a plain --limit is still taken natively, and applied",
      got[0] == 0 and not b.started() and got == oracle(b, ["--limit", "2", "orphans"]), got)
b = Box()
got = b.run(["--vault", b.vault, "outline", "Hub.md"], VV_VAULT="/nonexistent-vv-vault")
check("W4 (control) a --vault naming a real directory is still taken natively",
      got[0] == 0 and not b.started() and got[1].startswith(b"H0\t"), got)

# Operands are literal text to python, but the binary parses its command line
# again: a term that looks like a global flag, or a leading help flag, must
# stay in python rather than be re-read there.
for label, argv in (("a term named --limit", ["--limit", "1", "search", "--limit"]),
                    ("a second --limit pair", ["--limit", "1", "search", "alpha", "--limit", "1"]),
                    ("a term named --vault", ["search", "alpha", "--vault"]),
                    ("a phrase that splits into --limit 1 alpha", ["search", "--limit 1 alpha"]),
                    ("a phrase that splits into --help alpha", ["search", "--help alpha"])):
    b = Box()
    want = oracle(b, argv)
    got = b.run(argv, entry=[sys.executable, VV])
    check(f"W5[{label}] the python launcher with the scanner built gives pure python's answer", got == want, (got, want))
    got = b.run(argv, VV_PY_ENTRY=VV)
    check(f"W6[{label}] and so does the native entry", got == want, (got, want))

# ---- G: a global flag hands the refusal off ----
for label, argv in (("--limit", ["--limit", "2", "read"]), ("--vault", ["read", "--vault", "/nonexistent-vault"]),
                    ("--vault value-less", ["read", "a", "b", "c", "d", "--vault"])):
    b = Box()
    got = b.run(argv)
    check(f"G1[{label}] python answers when a global flag is present, with the whole argv",
          got[0] == 42 and [a for a, _ in b.handed()] == [[x.encode() for x in argv]], (got, b.handed()))

# ---- M: the metrics row of a native refusal ----
b = Box(metrics=True)
b.run(["read"])
rows = b.rows()
check("M1 exactly one row", len(rows) == 1, rows)
if rows:
    r = rows[0]
    line = "usage: read takes 1-3 positional args, got 0 \u2014 next: vv outline NOTE\n"
    check("M2 it names the op, the exit code, the kind and the engine",
          (r.get("op"), r.get("exit"), r.get("kind"), r.get("engine")) == ("read", 1, "usage", "native"), r)
    check("M3 out_bytes is the refusal line's UTF-8 length", r.get("out_bytes") == len(line.encode("utf-8")), r)
    check("M4 no success-only fields", not ({"cf_bytes", "ref", "sel", "fb"} & set(r)), r)
    check("M5 ms is a small non-negative number", isinstance(r.get("ms"), int) and 0 <= r["ms"] < 60_000, r)
b = Box(metrics=True)
b.run(["read"], VV_NO_METRICS="1")
check("M6 (control) VV_NO_METRICS suppresses the row", b.rows() == [], b.rows())

# ---- U: non-UTF-8 argv ----
if os.name == "posix":
    b = Box()
    bad = os.fsdecode(b"x\xffy")
    try:
        got = b.run(["outline", bad])
        ok = True
    except (UnicodeEncodeError, ValueError, OSError) as ex:
        got, ok = repr(ex), False
    check("U1 an undecodable argument does not crash the binary", ok and got[0] == 42 and b"panicked" not in got[2], got)
    check("U2 python receives each argument byte for byte",
          [a for a, _ in b.handed()] == [[b"outline", b"x\xffy"]], b.handed())

    # A search is the one command python delegates BACK to the binary, so an
    # argument the binary declines must not start a second round. A wrapper
    # interpreter counts the starts and refuses past a cap, so a regression
    # is a red check, never a process storm.
    cap_dir = mkdtemp("vv-nerr-cap-")
    counter, capped = os.path.join(cap_dir, "count"), os.path.join(cap_dir, "py")
    with open(capped, "w") as f:
        f.write(f'#!/bin/sh\necho x >> {shlex.quote(counter)}\n'
                f'if [ "$(wc -l < {shlex.quote(counter)})" -gt 4 ]; then exit 99; fi\n'
                f'exec {shlex.quote(sys.executable)} "$@"\n')
    os.chmod(capped, 0o755)
    def starts():
        n = len(open(counter).read().split()) if os.path.exists(counter) else 0
        if os.path.exists(counter):
            os.remove(counter)
        return n
    for label, argv in (("one term", ["search", bad]), ("with a plain term", ["search", "alpha", bad]),
                        ("with a flag", ["search", bad, "--files"])):
        b = Box()
        want = oracle(b, argv)
        got = b.run(argv, VV_PY_ENTRY=VV, VV_PYTHON=capped)
        n = starts()
        check(f"U3[{label}] a non-UTF-8 search term is answered once, with python's answer",
              got == want and n == 1, (got, want, n))
        # VV_PYTHON too: a binary this python started would count its own hand-off
        got = b.run(argv, entry=[capped, VV], VV_PYTHON=capped)
        n = starts()
        check(f"U4[{label}] and the python launcher answers it without delegating",
              got == want and n == 1, (got, want, n))
    # The marker means "python started this process" only when it names the
    # parent's pid; this suite IS the parent of the binaries it runs.
    me = str(os.getpid())
    b = Box()
    got = b.run(["search", bad], VV_FROM_PY=me)
    check("U5 a binary that python called never hands the call back",
          got[0] == 1 and got[2].startswith(b"engine: ") and not b.started(), got)
    b = Box()
    got = b.run(["outline", "\u00fcber"], VV_FROM_PY=me)
    check("U6 whatever the reason for declining", got[0] == 1 and got[2].startswith(b"engine: ") and not b.started(), got)
    b = Box()
    got = b.run(["search", "zzqq xxyy"], VV_FROM_PY=me)
    check("U7 (control) an ordinary miss is still answered for python",
          got[0] == 0 and got[1] == b"(0 of 0 matches)\n" and not b.started(), got)
    for label, value in (("another pid", "1"), ("empty", "")):
        b = Box()
        got = b.run(["outline", "\u00fcber"], VV_FROM_PY=value)
        check(f"U8[{label}] a marker that does not name the parent changes nothing",
              got[0] == 42 and b.started(), got)

    # The predicate itself, on every host (the filesystem case below needs a
    # volume that accepts such a name; APFS does not).
    probe = ("import os, sys; sys.path.insert(0, os.path.join(sys.argv[1], 'src')); import vv_impl as v; "
             "print(v._native_argv_ok(['plain']), v._native_argv_ok([os.fsdecode(b'x\\xffy')]))")
    def predicate(vault):
        r = subprocess.run([sys.executable, "-c", probe, REPO], capture_output=True, text=True, timeout=60,
                           env={"PATH": os.environ.get("PATH", ""), "HOME": mkdtemp("vv-nerr-h-"),
                                "VV_VAULT": vault, "VV_NO_METRICS": "1"})
        return r.stdout.strip() or r.stderr.strip()[-200:]
    check("U9a python delegates a plain operand in a plain vault, never an undecodable operand",
          predicate(mkdtemp("vv-nerr-pv-")) == "True False", predicate(mkdtemp("vv-nerr-pv-")))
    check("U9b and delegates nothing when the vault path itself is undecodable",
          predicate(os.fsdecode(b"/tmp/v\xffault")) == "False False", predicate(os.fsdecode(b"/tmp/v\xffault")))

    # A vault whose path is not valid UTF-8: the binary cannot take it from
    # VV_VAULT, so python must scan it itself rather than let the binary
    # search its default vault.
    odd = os.path.join(mkdtemp("vv-nerr-oddvault-").encode(), b"v\xffault")
    try:
        os.makedirs(os.path.join(odd, b".obsidian"))
        with open(os.path.join(odd, b"Only.md"), "w") as f:
            f.write("# Only\n\nunique-token-here\n")
        made = True
    except OSError:
        made = False                    # a filesystem that refuses such a name
    if made:
        b = Box()
        e = dict(b.env, VV_VAULT=os.fsdecode(odd), VV_NO_METRICS="1")
        e.pop("VV_PY_ENTRY")
        r = subprocess.run([sys.executable, VV, "search", "unique-token-here", "--files"], capture_output=True,
                           env=e, timeout=120, cwd=b.base)
        check("U9c a search in a vault with an undecodable path is answered from that vault",
              r.returncode == 0 and r.stdout == b"Only.md\n(1 of 1 matches)\n", (r.returncode, r.stdout, r.stderr))

# A vault path that is not UTF-8: python keeps the bytes; the native entry
# cannot, and used to fall back to the default vault and write there.
b = Box()
default_note = os.path.join(b.home, "Documents", "Obsidian Vault", "Area", "Solo.md")
os.makedirs(os.path.dirname(default_note))
with open(default_note, "w") as f:
    f.write("default\n")
got = b.run(["append", "Area/Solo.md", "x"], VV_VAULT=os.fsencode(b.base) + b"/x\xff/../vault")
check("U10 a VV_VAULT that is not UTF-8 is handed to python, and the default vault is not written",
      b.started() and got[0] == 42 and open(default_note).read() == "default\n", got)

# ---- P: the post-stdin patch hand-off uses the shared launcher ----
# A patch whose body is not valid UTF-8 passes every pre-stdin check natively,
# then hands the consumed bytes to python: the one path through
# exec_python_with_stdin that needs no second writer.
def patch_handoff(**env):
    b = Box()
    rc, out, _ = b.run(["outline", "Hub.md"])
    sha = [l.split("\t")[-1] for l in out.decode().splitlines() if l.startswith("H2\t")][0]
    got = b.run(["patch", "Hub.md", "H2", sha], stdin=BODY, **env)
    return b, got, sha

BODY = b"## Details\n\n\xff\n"
b, got, sha = patch_handoff()
want_argv = [b"--vault", os.fsencode(b.vault), b"patch", b"Hub.md", b"H2", sha.encode()]
check("P1 the post-stdin hand-off reaches VV_PY_ENTRY with the consumed body and the vault",
      got[0] == 42 and b.handed() == [(want_argv, hashlib.sha256(BODY).hexdigest())], (got, b.handed()))
wrapper = os.path.join(mkdtemp("vv-nerr-wrap-"), "py")
with open(wrapper, "w") as f:
    f.write(f"#!/bin/sh\necho wrapped >> \"$VV_NERR_MARK.wrap\"\nexec {shlex.quote(sys.executable)} \"$@\"\n")
os.chmod(wrapper, os.stat(wrapper).st_mode | stat.S_IXUSR)
b, got, sha = patch_handoff(VV_PYTHON=wrapper)
check("P2 and honours VV_PYTHON", os.path.exists(b.mark + ".wrap") and b.started() and got[0] == 42, got)
missing = os.path.join(mkdtemp("vv-nerr-nopy-"), "python")
b, got, sha = patch_handoff(VV_PYTHON=missing)
check("P3 an unrunnable interpreter is the `engine:` refusal with its next step, exit 1",
      got[0] == 1 and got[2].decode() == f"engine: python engine unavailable ({missing} not runnable) \u2014 next: install python3, or set VV_PYTHON\n"
      and not b.started(), got)
check("P4 the vault is untouched when the hand-off cannot start",
      open(os.path.join(b.vault, "Hub.md"), "rb").read() == fixture.NOTES["Hub.md"].encode(), "Hub.md changed")
b, got, sha = patch_handoff(VV_FROM_PY=str(os.getpid()))
check("P5 the post-stdin launcher does not hand back to a python parent either",
      got[0] == 1 and got[2].startswith(b"engine: ") and not b.started(), got)
if os.name == "posix":
    # A read error part-way: a non-blocking pipe with some bytes in it and the
    # writer still open gives the bytes, then EAGAIN instead of end-of-file.
    b = Box()
    rc, out, _ = b.run(["outline", "Hub.md"])
    sha = [l.split("\t")[-1] for l in out.decode().splitlines() if l.startswith("H2\t")][0]
    rd, wr = os.pipe()
    os.set_blocking(rd, False)
    os.write(wr, b"## Details\n\nonly the first half")
    try:
        r = subprocess.run([VRUST, "patch", "Hub.md", "H2", sha], stdin=rd, capture_output=True, env=b.env,
                           timeout=120, cwd=b.base)
    finally:
        os.close(rd); os.close(wr)
    check("P6 a body that could not be read whole is refused, never applied or forwarded short",
          r.returncode == 1 and r.stderr.startswith(b"io: could not read the replacement body") and not b.started()
          and open(os.path.join(b.vault, "Hub.md"), "rb").read() == fixture.NOTES["Hub.md"].encode(),
          (r.returncode, r.stdout, r.stderr))

# ---- D: stage 1d refusals (dirty, utf8, unreadable, find_sec, patch, set/unset, read, show) ----
# D1: dirty gate (exit 4), dotfile filtering, lexicographic order, empty VV_JOURNAL_ROOT
for argv in (["set", "Area/Solo.md", "status", "done"], ["unset", "Area/Solo.md", "status"],
             ["append", "Area/Solo.md", "x"], ["appendsec", "Hub.md", "H2", "x"],
             ["patch", "Hub.md", "H2", "00000000"]):
    b = Box()
    jroot = os.path.join(b.base, "journals")
    vkey = hashlib.sha256(os.path.realpath(b.vault).encode()).hexdigest()[:12]
    jdir = os.path.join(jroot, vkey)
    os.makedirs(os.path.join(jdir, ".dot-ignored"))
    got = b.run(argv, stdin=b"x\n", VV_JOURNAL_ROOT=jroot)
    check(f"D1a[{argv[0]}] dotfile in journal dir does not trigger dirty gate",
          got[0] != 4 and not b.started(), got)
    os.makedirs(os.path.join(jdir, "z-later"))
    os.makedirs(os.path.join(jdir, "a-first"))
    want_r = subprocess.run([sys.executable, VV] + argv, input=b"x\n", capture_output=True,
                            env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_JOURNAL_ROOT=jroot),
                            timeout=120, cwd=b.base)
    want = (want_r.returncode, want_r.stdout, want_r.stderr)
    got = b.run(argv, stdin=b"x\n", VV_JOURNAL_ROOT=jroot)
    check(f"D1b[{argv[0]}] pending journal is refused natively (exit 4) naming lexicographically first entry",
          not b.started() and got == want and got[0] == 4 and b"a-first" in got[2], (got, want))

# set bad-key runs BEFORE dirty gate (python order)
b = Box()
jroot = os.path.join(b.base, "journals")
vkey = hashlib.sha256(os.path.realpath(b.vault).encode()).hexdigest()[:12]
os.makedirs(os.path.join(jroot, vkey, "pending"))
got = b.run(["set", "Area/Solo.md", "a=b", "c"], VV_JOURNAL_ROOT=jroot)
want_r = subprocess.run([sys.executable, VV, "set", "Area/Solo.md", "a=b", "c"], capture_output=True,
                        env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_JOURNAL_ROOT=jroot),
                        timeout=120, cwd=b.base)
check("D1c set bad-key refusal outranks dirty gate natively",
      not b.started() and got == (want_r.returncode, want_r.stdout, want_r.stderr) and got[0] == 1, got)

# empty VV_JOURNAL_ROOT falls back to HOME/.cache/vv/journals like python
b = Box()
vkey = hashlib.sha256(os.path.realpath(b.vault).encode()).hexdigest()[:12]
os.makedirs(os.path.join(b.home, ".cache", "vv", "journals", vkey, "home-j"))
got = b.run(["set", "Area/Solo.md", "status", "done"], VV_JOURNAL_ROOT="")
check("D1d empty VV_JOURNAL_ROOT uses HOME cache dir like python",
      not b.started() and got[0] == 4 and b"home-j" in got[2], got)

# glob metacharacters in VV_JOURNAL_ROOT: native gate, python gate, and doctor agree
b = Box()
jroot_glob = os.path.join(b.base, "journals[old]")
vkey = hashlib.sha256(os.path.realpath(b.vault).encode()).hexdigest()[:12]
os.makedirs(os.path.join(jroot_glob, vkey, "glob-j"))
got = b.run(["set", "Area/Solo.md", "status", "done"], VV_JOURNAL_ROOT=jroot_glob)
want_r = subprocess.run([sys.executable, VV, "set", "Area/Solo.md", "status", "done"], capture_output=True,
                        env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_JOURNAL_ROOT=jroot_glob),
                        timeout=120, cwd=b.base)
doc_r = subprocess.run([sys.executable, VV, "doctor"], capture_output=True,
                       env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_JOURNAL_ROOT=jroot_glob),
                       timeout=120, cwd=b.base)
check("D1e VV_JOURNAL_ROOT with glob metacharacters blocks both engines and is visible to doctor",
      not b.started() and got == (want_r.returncode, want_r.stdout, want_r.stderr) and got[0] == 4
      and b"glob-j" in got[2] and doc_r.returncode == 4 and b"glob-j" in doc_r.stdout, (got, doc_r.returncode, doc_r.stdout))

# D2: utf8 exit 5 across every CPython UTF-8 error class
UTF8_CASES = [
    ("start-ff", b"# ok\n\xff\n"),
    ("start-80", b"# ok\n\x80\n"),
    ("overlong-c0", b"# ok\n\xc0\xaf\n"),
    ("trunc-2", b"# ok\n\xc2"),
    ("bad-cont-2", b"# ok\n\xc2 "),
    ("trunc-3-1", b"# ok\n\xe2"),
    ("trunc-3-2", b"# ok\n\xe2\x82"),
    ("overlong-e0", b"# ok\n\xe0\x80\xaf"),
    ("surrogate-ed", b"# ok\n\xed\xa0\x80"),
    ("trunc-surrogate-ed", b"# ok\n\xed\xa0"),
    ("bad-cont-3", b"# ok\n\xe2\x82 "),
    ("trunc-4-1", b"# ok\n\xf0"),
    ("trunc-4-2", b"# ok\n\xf0\x9f"),
    ("trunc-4-3", b"# ok\n\xf0\x9f\x98"),
    ("overlong-f0", b"# ok\n\xf0\x80\x80\x80"),
    ("out-of-range-f4", b"# ok\n\xf4\x90\x80\x80"),
    ("bad-cont-4", b"# ok\n\xf0\x9f\x20\x80"),
]
for label, raw in UTF8_CASES:
    b = Box()
    with open(os.path.join(b.vault, "BadUtf8.md"), "wb") as f_:
        f_.write(raw)
    want = oracle(b, ["outline", "BadUtf8.md"])
    got = b.run(["outline", "BadUtf8.md"])
    check(f"D2a[{label}] utf8 exit 5 matches CPython byte-for-byte natively",
          not b.started() and got == want and got[0] == 5, (got, want))

for cmd_argv in (["head", "BadUtf8.md"], ["read", "BadUtf8.md", "H1"], ["show", "BadUtf8.md"],
                 ["links", "BadUtf8.md"], ["set", "BadUtf8.md", "k", "v"], ["unset", "BadUtf8.md", "k"],
                 ["append", "BadUtf8.md", "x"], ["appendsec", "BadUtf8.md", "H1", "x"],
                 ["patch", "BadUtf8.md", "H1", "00000000"]):
    b = Box()
    with open(os.path.join(b.vault, "BadUtf8.md"), "wb") as f_:
        f_.write(b"# bad\n\xff\n")
    want = oracle(b, cmd_argv)
    got = b.run(cmd_argv, stdin=b"x\n")
    check(f"D2b[{cmd_argv[0]}] utf8 exit 5 answered natively",
          not b.started() and got == want and got[0] == 5, (got, want))

if os.name == "posix" and os.geteuid() != 0:
    b = Box()
    p_ = os.path.join(b.vault, "NoRead.md")
    with open(p_, "w") as f_:
        f_.write("# secret\n")
    os.chmod(p_, 0)
    try:
        want = oracle(b, ["outline", "NoRead.md"])
        got = b.run(["outline", "NoRead.md"])
        check("D2c permission denied on note read is refused natively with python's bytes",
              not b.started() and got == want and got[0] == 1, (got, want))
    finally:
        os.chmod(p_, 0o644)

# D3: section refusals (including py_repr quotes, sha8 ambiguity, non-ASCII handoff),
# patch stale metrics, U+001C block scalar parity
b = Box()
with open(os.path.join(b.vault, "SecEdge.md"), "w") as f_:
    f_.write("---\nblock: |\x1c\n  line1\n---\n\n# A\n\n## It's dup\n\nsame\n\n## It's dup\n\nsame\n\n## Caf\u00e9\n\nx\n\n## Caf\u00e9\n\ny\n")
# quotes in py_repr ("It's dup" uses double quotes in Python repr)
want = oracle(b, ["read", "SecEdge.md", "It's dup"])
got = b.run(["read", "SecEdge.md", "It's dup"])
check("D3a ambiguous section with single quote uses Python double-quote repr natively",
      not b.started() and got == want and b'"It\'s dup"' in got[2], (got, want))
# identical content sha8 ambiguity
rc_o, out_o, _ = b.run(["outline", "SecEdge.md"])
dup_sha = [l.split("\t")[-1] for l in out_o.decode().splitlines() if l.startswith("H2\t")][0]
want = oracle(b, ["read", "SecEdge.md", "--hash", dup_sha])
got = b.run(["read", "SecEdge.md", "--hash", dup_sha])
check("D3b ambiguous content sha8 refused natively with python's bytes",
      not b.started() and got == want and b"have content sha8" in got[2], (got, want))
# non-ASCII ambiguous title safely hands off (py_repr returns None)
got = b.run(["read", "SecEdge.md", "Caf\u00e9"])
check("D3c non-ASCII ambiguous section hands off cleanly to python",
      b.started() and got[0] == 42, got)
# U+001C after block scalar marker `|` is refused natively just like python
if os.path.exists(b.mark):
    os.remove(b.mark)
want = oracle(b, ["set", "SecEdge.md", "block", "new"])
got = b.run(["set", "SecEdge.md", "block", "new"])
check("D3d block scalar with trailing U+001C is refused natively",
      not b.started() and got == want and got[0] == 1 and b"multi-line/block" in got[2], (got, want))

# colon-bearing key with block scalar (`foo:bar: |`): both engines refuse unset, note untouched
b_col = Box()
col_body = "---\nfoo:bar: |\n  line1\n  line2\n---\n# C\n"
with open(os.path.join(b_col.vault, "Col.md"), "w") as f_:
    f_.write(col_body)
want = oracle(b_col, ["unset", "Col.md", "foo:bar"])
got = b_col.run(["unset", "Col.md", "foo:bar"])
check("D3f unset on colon-bearing block scalar refused identically by both engines",
      not b_col.started() and got == want and got[0] == 1 and b"multi-line/block" in got[2]
      and open(os.path.join(b_col.vault, "Col.md")).read() == col_body, (got, want))

# U+001C whitespace in heading delimiter & title trimming matches python (no wrong-section write)
b_ws = Box()
ws_body = "#\x1cAlpha\n\nbody\n\n## Title\n\none\n\n## Title\x1c\n\ntwo\n"
with open(os.path.join(b_ws.vault, "Ws.md"), "w") as f_:
    f_.write(ws_body)
want = oracle(b_ws, ["read", "Ws.md", "Alpha"])
got = b_ws.run(["read", "Ws.md", "Alpha"])
check("D3g heading separated by U+001C matches python natively",
      not b_ws.started() and got == want and got[0] == 0, (got, want))
want = oracle(b_ws, ["appendsec", "Ws.md", "Title\x1c", "- x"])
got = b_ws.run(["appendsec", "Ws.md", "Title\x1c", "- x"])
check("D3h Title vs Title+U+001C is ambiguous in both engines (never writes wrong section)",
      not b_ws.started() and got == want and got[0] == 1 and b"ambiguous:" in got[2]
      and open(os.path.join(b_ws.vault, "Ws.md")).read() == ws_body, (got, want))

# patch stale / H0 / utf8 / section-miss metrics row parity with python (cf_bytes + sel preserved)
def metrics_norm(row):
    return {k: v for k, v in row.items() if k not in ("ts", "ms", "engine", "fb")}

for label, argv, stdin_b in (
    ("patch-stale", ["patch", "Hub.md", "H2", "00000000"], b"x\n"),
    ("patch-h0", ["patch", "Hub.md", "H0", "69e4e87e"], b"x\n"),
    ("read-sec-miss", ["read", "Hub.md", "Nope"], b""),
    ("unset-no-key", ["unset", "Area/Solo.md", "nope"], b""),
):
    bn, bp = Box(metrics=True), Box(metrics=True)
    got = bn.run(argv, stdin=stdin_b)
    py_env = dict(bp.env, VV_ENGINE="python")
    py_env.pop("VV_NO_METRICS", None)
    subprocess.run([sys.executable, VV] + argv, input=stdin_b, capture_output=True, env=py_env, timeout=120, cwd=bp.base)
    rn, rp = (bn.rows() or [{}])[-1], (bp.rows() or [{}])[-1]
    check(f"D3e[{label}] refusal metrics row matches python (cf_bytes, sel, out_bytes, kind, exit)",
          not bn.started() and metrics_norm(rn) == metrics_norm(rp) and rn.get("engine") == "native",
          (rn, rp))

# ---- E: stage 1e unknown command with difflib / alias suggestions ----
for label, argv in (("difflib typo", ["outlne"]), ("substring", ["outlin"]),
                    ("alias journal", ["journal"]), ("uppercase no hint", ["OUTLINE"]),
                    ("no match", ["zzzzzz"]), ("slash typo", ["foo/outlne"]),
                    ("control char", ["bad\x01cmd"]), ("separator", ["a \u2014 next: b"])):
    b = Box()
    want = oracle(b, argv)
    got = b.run(argv)
    check(f"E1[{label}] unknown command answered natively with python's exact bytes",
          not b.started() and got == want and got[0] == 1, (got, want))

b = Box()
want = oracle(b, ["caf\u00e9"])
got = b.run(["caf\u00e9"])
check("E2 non-ASCII unknown command answered natively with python's exact bytes",
      not b.started() and got == want and got[0] == 1, (got, want))
b = Box()
got = b.run(["--limit", "2", "outlne"])
check("E3 unknown command with global flag hands off cleanly to python", b.started() and got[0] == 42, got)
b = Box(metrics=True)
b.run(["outlne"])
rows = b.rows()
check("E4 unknown command logs usage error row natively",
      len(rows) == 1 and (rows[0].get("op"), rows[0].get("exit"), rows[0].get("kind"), rows[0].get("engine"))
      == ("outlne", 1, "usage", "native"), rows)
# E5: quotes, backslashes, newlines, control chars in unknown op stay valid JSON and round-trip
for label, bad_op in (("quotes", 'read "My Note" H1'), ("backslash", r"bad\cmd"),
                      ("newline", "bad\ncmd"), ("control", "bad\x01cmd")):
    b = Box(metrics=True)
    b.run([bad_op])
    try:
        rows = b.rows()
        ok_json = len(rows) == 1 and rows[0].get("op") == bad_op
    except json.JSONDecodeError as ex:
        rows, ok_json = repr(ex), False
    check(f"E5[{label}] unknown command op is valid JSON and round-trips in metrics",
          not b.started() and ok_json, rows)

# ---- F: stage 1f native write forms (append 3-arg, prepend, daily-append, new) ----
# F1: dirty gate (exit 4) on prepend, daily-append, new, and 3-arg append
for label, argv in (
    ("append-3arg", ["append", "Hub.md", "Details", "- x"]),
    ("prepend", ["prepend", "Area/Solo.md", "- top"]),
    ("daily-append", ["daily-append", "- item"]),
    ("new", ["new", "FreshNote"]),
):
    b = Box()
    jroot = os.path.join(b.base, "journals")
    vkey = hashlib.sha256(os.path.realpath(b.vault).encode()).hexdigest()[:12]
    os.makedirs(os.path.join(jroot, vkey, "a-pending"))
    want_r = subprocess.run([sys.executable, VV] + argv, capture_output=True,
                            env=dict(b.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_JOURNAL_ROOT=jroot),
                            timeout=120, cwd=b.base)
    got = b.run(argv, VV_JOURNAL_ROOT=jroot)
    check(f"F1[{label}] dirty gate refuses natively (exit 4) with python's exact bytes",
          not b.started() and got == (want_r.returncode, want_r.stdout, want_r.stderr) and got[0] == 4,
          (got, (want_r.returncode, want_r.stdout, want_r.stderr)))

# F2: 3-arg append (hit by title/id/prefix, ambiguous, unresolvable quoting refusal, metrics op=appendsec sel=id)
for label, argv in (
    ("by-title", ["append", "Hub.md", "Details", "- via 3-arg"]),
    ("by-prefix", ["append", "Hub.md", "Today", "- prefix hit"]),
    ("ambiguous", ["append", "Hub.md", "Dup", "- x"]),
    ("not-a-section", ["append", "Hub.md", "Nope", "- x"]),
):
    bn, bp = Box(metrics=True), Box(metrics=True)
    got = bn.run(argv)
    py_env = dict(bp.env, VV_ENGINE="python")
    py_env.pop("VV_NO_METRICS", None)
    pr = subprocess.run([sys.executable, VV] + argv, capture_output=True, env=py_env, timeout=120, cwd=bp.base)
    want = (pr.returncode, pr.stdout, pr.stderr)
    same_file = open(os.path.join(bn.vault, "Hub.md"), "rb").read() == open(os.path.join(bp.vault, "Hub.md"), "rb").read()
    rn, rp = (bn.rows() or [{}])[-1], (bp.rows() or [{}])[-1]
    check(f"F2[{label}] 3-arg append matches python bytes, file, and metrics natively",
          not bn.started() and got == want and same_file and metrics_norm(rn) == metrics_norm(rp)
          and rn.get("engine") == "native",
          (got, want, rn, rp))

# F3: prepend (closing --- with no trailing newline, empty frontmatter, bom+crlf, utf8 exit 5, metrics parity)
for label, raw, argv in (
    ("fm-no-tail", b"---\nk: v\n---", ["prepend", "Edge.md", "- first"]),
    ("empty-fm", b"---\n---\nbody\n", ["prepend", "Edge.md", "- first"]),
    ("bom-crlf", "\ufeff---\r\nk: v\r\n---\r\nbody\r\n".encode("utf-8"), ["prepend", "Edge.md", "a\nb"]),
    ("bad-utf8", b"# bad\n\xff\n", ["prepend", "Edge.md", "x"]),
):
    bn, bp = Box(metrics=True), Box(metrics=True)
    for bx in (bn, bp):
        with open(os.path.join(bx.vault, "Edge.md"), "wb") as f_:
            f_.write(raw)
    got = bn.run(argv)
    py_env = dict(bp.env, VV_ENGINE="python")
    py_env.pop("VV_NO_METRICS", None)
    pr = subprocess.run([sys.executable, VV] + argv, capture_output=True, env=py_env, timeout=120, cwd=bp.base)
    want = (pr.returncode, pr.stdout, pr.stderr)
    same_file = open(os.path.join(bn.vault, "Edge.md"), "rb").read() == open(os.path.join(bp.vault, "Edge.md"), "rb").read()
    rn, rp = (bn.rows() or [{}])[-1], (bp.rows() or [{}])[-1]
    check(f"F3[{label}] prepend matches python bytes, file, and metrics natively",
          not bn.started() and got == want and same_file and metrics_norm(rn) == metrics_norm(rp)
          and rn.get("engine") == "native", (got, want, rn, rp))

# F4: daily-append (Today H2 + H3, EOF fallback, CRLF, missing, ambiguous standups, ambiguous Today, stem-only match, unreadable Standups, metrics parity)
def _setup_standups(bx, files):
    sd = os.path.join(bx.vault, "Standups")
    os.makedirs(sd, exist_ok=True)
    for name, body in files.items():
        with open(os.path.join(sd, name), "wb") as f_:
            f_.write(body)

for label, files, today_val, text_arg in (
    ("today-h3", {"Standup 2026-12-06.md": b"# S\n\n## Today (Sun)\n\n- a\n\n### Sub\n\n- b\n\n## Later\n\n- c\n"}, "2026-12-06", "- new"),
    ("eof-fallback", {"Standup 2026-12-06.md": b"# S\n\n## Yesterday\n\n- y\n"}, "2026-12-06", "- end"),
    ("crlf", {"Standup 2026-12-06.md": b"# S\r\n\r\n## Today\r\n\r\n- a\r\n\r\n## Later\r\n\r\n- b\r\n"}, "2026-12-06", "- crlf"),
    ("missing", {}, "2026-12-06", "- x"),
    ("ambig-standup", {"Standup 2026-12-06 a.md": b"# a\n", "Standup 2026-12-06 b.md": b"# b\n"}, "2026-12-06", "- x"),
    ("ambig-today", {"Standup 2026-12-06.md": b"## Today\n\n- a\n\n## Today (2)\n\n- b\n"}, "2026-12-06", "- x"),
    ("today-ext-no-overlap", {"A.md": b"# A\n"}, ".md", "- x"),
):
    bn, bp = Box(metrics=True), Box(metrics=True)
    _setup_standups(bn, files)
    _setup_standups(bp, files)
    got = bn.run(["daily-append", text_arg], VV_TODAY=today_val)
    py_env = dict(bp.env, VV_ENGINE="python", VV_TODAY=today_val)
    py_env.pop("VV_NO_METRICS", None)
    pr = subprocess.run([sys.executable, VV, "daily-append", text_arg], capture_output=True, env=py_env, timeout=120, cwd=bp.base)
    want = (pr.returncode, pr.stdout, pr.stderr)
    same_files = all(
        open(os.path.join(bn.vault, "Standups", n), "rb").read() == open(os.path.join(bp.vault, "Standups", n), "rb").read()
        for n in files
    )
    rn, rp = (bn.rows() or [{}])[-1], (bp.rows() or [{}])[-1]
    check(f"F4[{label}] daily-append matches python bytes, file, and metrics natively",
          not bn.started() and got == want and same_files and metrics_norm(rn) == metrics_norm(rp)
          and rn.get("engine") == "native", (got, want, rn, rp))

if os.name == "posix" and os.geteuid() != 0:
    bn, bp = Box(), Box()
    for bx in (bn, bp):
        os.makedirs(os.path.join(bx.vault, "Standups"), exist_ok=True)
        os.chmod(os.path.join(bx.vault, "Standups"), 0)
    try:
        got = bn.run(["daily-append", "- x"], VV_TODAY="2026-12-06")
        pr = subprocess.run([sys.executable, VV, "daily-append", "- x"], capture_output=True,
                            env=dict(bp.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_TODAY="2026-12-06"),
                            timeout=120, cwd=bp.base)
        want = (pr.returncode, pr.stdout, pr.stderr)
        check("F4[unreadable-standups] daily-append refuses unreadable Standups/ natively",
              not bn.started() and got == want and got[0] == 1, (got, want))
    finally:
        for bx in (bn, bp):
            os.chmod(os.path.join(bx.vault, "Standups"), 0o755)

# F4-handoff: glob metacharacters in VV_TODAY hand off cleanly
b = Box()
got = b.run(["daily-append", "- x"], VV_TODAY="2026-*")
check("F4[glob-today] daily-append hands off cleanly on glob metacharacters in VV_TODAY",
      b.started() and got[0] == 42, got)

# F5: new (exact-vs-prefix templates, duplicate exact across subfolders, stem-only match, unterminated FM, empty --template, repeated key, no orphan dirs, metrics parity, handoffs)
def _setup_tmpls(bx):
    for rel_, body in (
        ("Templates/Sub1/Dup.md", "---\ntype: a\n---\n# a\n"),
        ("Templates/Sub2/Dup.md", "---\ntype: b\n---\n# b\n"),
        ("Templates/PrefA.md", "---\ntype: pa\n---\n# pa\n"),
        ("Templates/PrefB.md", "---\ntype: pb\n---\n# pb\n"),
        ("Templates/Exact.md", "---\ntype: ex\n---\n# ex\n"),
        ("Templates/ExactMore.md", "---\ntype: exm\n---\n# exm\n"),
        ("Templates/Unterm.md", "---\ntype: broken\n# no close\n"),
        ("Templates/EmptyFm.md", "---\n---\n# empty\n"),
    ):
        p_ = os.path.join(bx.vault, rel_)
        os.makedirs(os.path.dirname(p_), exist_ok=True)
        with open(p_, "w") as f_:
            f_.write(body)

for label, argv, out_rel in (
    ("exact-beats-prefix", ["new", "Ex1", "--template", "Exact"], "Ex1.md"),
    ("ambig-exact-subfolders", ["new", "Dup1", "--template", "Dup"], None),
    ("ambig-prefix", ["new", "Pref1", "--template", "Pref"], None),
    ("template-with-ext", ["new", "BadExt", "--template", "Task.md"], None),
    ("unterm-fm-refused", ["new", "Un1", "--template", "Unterm", "--status", "open"], None),
    ("unterm-fm-no-kv-ok", ["new", "Un2", "--template", "Unterm"], "Un2.md"),
    ("empty-fm-add-kv", ["new", "Em1", "--template", "EmptyFm", "--status", "open", "--status", "done"], "Em1.md"),
    ("empty-template-arg", ["new", "Blank1", "--template", ""], "Blank1.md"),
    ("value-starting-with-dashes-spaced", ["new", "DashVal", "--note", "-- not a flag"], "DashVal.md"),
):
    bn, bp = Box(metrics=True), Box(metrics=True)
    _setup_tmpls(bn)
    _setup_tmpls(bp)
    got = bn.run(argv)
    py_env = dict(bp.env, VV_ENGINE="python")
    py_env.pop("VV_NO_METRICS", None)
    pr = subprocess.run([sys.executable, VV] + argv, capture_output=True, env=py_env, timeout=120, cwd=bp.base)
    want = (pr.returncode, pr.stdout, pr.stderr)
    if out_rel is not None:
        fn_ = os.path.join(bn.vault, out_rel)
        fp_ = os.path.join(bp.vault, out_rel)
        same_file = os.path.exists(fn_) and os.path.exists(fp_) and open(fn_, "rb").read() == open(fp_, "rb").read()
    else:
        same_file = True
    rn, rp = (bn.rows() or [{}])[-1], (bp.rows() or [{}])[-1]
    check(f"F5[{label}] new matches python bytes, file, and metrics natively",
          not bn.started() and got == want and same_file and metrics_norm(rn) == metrics_norm(rp)
          and rn.get("engine") == "native", (got, want, rn, rp))

# F5[template-with-ext-alt]: with both Task.md and `Task.md alternate.md`, `--template Task.md` selects only the latter
bn, bp = Box(), Box()
for bx in (bn, bp):
    with open(os.path.join(bx.vault, "Templates", "Task.md alternate.md"), "w") as f_:
        f_.write("# alt\n")
want = oracle(bp, ["new", "AltOut", "--template", "Task.md"])
got = bn.run(["new", "AltOut", "--template", "Task.md"])
check("F5[template-with-ext-alt] --template Task.md matches only stems starting with Task.md",
      not bn.started() and got == want and got[0] == 0
      and open(os.path.join(bn.vault, "AltOut.md")).read() == "# alt\n", (got, want))

# F5[nested-refusal-no-orphan-dir]: neither engine leaves empty parent directories behind on template refusal
bn, bp = Box(), Box()
want = oracle(bp, ["new", "NestedFail/Deep/X", "--template", "NoSuch"])
got = bn.run(["new", "NestedFail/Deep/X", "--template", "NoSuch"])
check("F5[nested-refusal-no-orphan-dir] refused nested new leaves no parent directory in either engine",
      not bn.started() and got == want and got[0] == 1
      and not os.path.exists(os.path.join(bn.vault, "NestedFail"))
      and not os.path.exists(os.path.join(bp.vault, "NestedFail")), (got, want))

# F5-handoff: glob chars, leading dot, slash, symlinked template dir, or dir named like a template hand off cleanly without writing
for label, argv in (
    ("glob-star", ["new", "SubG/G1", "--template", "Ta*"]),
    ("leading-dot", ["new", "SubG/G2", "--template", ".hidden"]),
    ("slash", ["new", "SubG/G3", "--template", "Sub/Task"]),
):
    b = Box()
    got = b.run(argv)
    check(f"F5-handoff[{label}] new hands off cleanly without creating parent dirs",
          b.started() and got[0] == 42 and not os.path.exists(os.path.join(b.vault, "SubG")), got)

b = Box()
os.makedirs(os.path.join(b.vault, "RealTmpl"))
os.symlink(os.path.join(b.vault, "RealTmpl"), os.path.join(b.vault, "Templates", "LinkDir"))
got = b.run(["new", "SubSym/S1", "--template", "Task"])
check("F5-handoff[symlink-dir] new hands off cleanly when Templates/ contains a symlinked dir",
      b.started() and got[0] == 42 and not os.path.exists(os.path.join(b.vault, "SubSym")), got)

b = Box()
os.makedirs(os.path.join(b.vault, "Templates", "Task Dir.md"))
got = b.run(["new", "SubDir/S1", "--template", "Task"])
check("F5-handoff[dir-named-like-template] new hands off cleanly when a dir matches `<tmpl>*.md`",
      b.started() and got[0] == 42 and not os.path.exists(os.path.join(b.vault, "SubDir")), got)

# F6: vault path with glob metacharacters (`[Notes]`) and owner-only 0600 permissions on native writes
bn, bp = Box(), Box()
gn, gp = os.path.join(bn.base, "Work [Notes]"), os.path.join(bp.base, "Work [Notes]")
for gv in (gn, gp):
    fixture.build(gv)
    os.makedirs(os.path.join(gv, "Standups"), exist_ok=True)
    with open(os.path.join(gv, "Standups", "Standup 2026-12-06.md"), "w") as f_:
        f_.write("# S\n\n## Today\n\n- a\n")
for label, argv, extra_env in (
    ("new-template", ["new", "FromGlobVault", "--template", "Task"], {}),
    ("daily-append", ["daily-append", "- glob vault"], {"VV_TODAY": "2026-12-06"}),
):
    got = bn.run(argv, VV_VAULT=gn, **extra_env)
    pr = subprocess.run([sys.executable, VV] + argv, capture_output=True,
                        env=dict(bp.env, VV_ENGINE="python", VV_NO_METRICS="1", VV_VAULT=gp, **extra_env),
                        timeout=120, cwd=bp.base)
    want = (pr.returncode, pr.stdout, pr.stderr)
    check(f"F6[glob-vault-{label}] vault path with brackets works identically in both engines",
          not bn.started() and got == want and got[0] == 0, (got, want))

if os.name == "posix":
    b = Box()
    os.makedirs(os.path.join(b.vault, "Standups"), exist_ok=True)
    standup_p = os.path.join(b.vault, "Standups", "Standup 2026-12-06.md")
    with open(standup_p, "w") as f_:
        f_.write("# S\n\n## Today\n\n- a\n")
    for p_ in (os.path.join(b.vault, "Hub.md"), os.path.join(b.vault, "Area", "Solo.md"), standup_p):
        os.chmod(p_, 0o600)
    b.run(["new", "PrivateNote"])
    b.run(["prepend", "Area/Solo.md", "- top"])
    b.run(["append", "Hub.md", "Details", "- sec"])
    b.run(["daily-append", "- today"], VV_TODAY="2026-12-06")
    modes = {
        rel_: stat.S_IMODE(os.stat(os.path.join(b.vault, rel_)).st_mode)
        for rel_ in ("PrivateNote.md", "Area/Solo.md", "Hub.md", "Standups/Standup 2026-12-06.md")
    }
    check("F6[owner-only-0600] native writes create/replace notes with mode 0600 (never widening to 0644)",
          not b.started() and all(m == 0o600 for m in modes.values()), {k: oct(v) for k, v in modes.items()})

print(f"\n{len(fails)} failures" if fails else "\nALL PASS (native errors)")
sys.exit(1 if fails else 0)
