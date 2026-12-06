#!/usr/bin/env python3
"""vv — fast, terse, agent-friendly CLI for Obsidian vaults.

Read:    outline NOTE · read NOTE [SEC | --section SEC | --hash SHA8] · head NOTE
         show NOTE [--max-bytes N] [--from SEC]
         resolve NAME · search TERMS [--k N] [--w CHARS] [--files]
Write:   patch NOTE SEC SHA8 <stdin · appendsec NOTE SEC TEXT · append NOTE TEXT · prepend NOTE TEXT
         set NOTE KEY VALUE · unset NOTE KEY · new PATH [--template T] [--k v ...]
Relocate rename NOTE NEWNAME [--apply [SHA8]] · move NOTE DESTFOLDER [--apply [SHA8]] · trash NOTE [--apply [SHA8]]
         link-aware + journaled. Dry-run prints a plan SHA8; --apply SHA8 executes
         exactly that reviewed plan (exit 3 if the plan drifted). Never bare `mv`.
         One note per call; anything after the operands except --apply [SHA8] is refused.
Graph:   backlinks NOTE · links NOTE · impact NOTE · orphans [FOLDER] · deadends · unresolved\nMisc:    templates
Query:   board FOLDER [k=v ...] · tags [--counts] · props KEY [FOLDER]
Agent:   changed --since <epoch|ISO> · batch  (JSONL read-ops on stdin, one process)
Daily:   daily-append TEXT   (today's standup note; creates from convention if missing)
Health:  doctor [--rollback | --discard] · lint [--quick [--limit N]] · index [--rebuild]

NOTE = vault-relative path OR bare name (wikilink-style resolution) OR a bare id:
       digits ('24995', quote '#24995') name the unique note titled '24995 - …'.
SEC  = an outline id (H3) or the heading title exactly as `outline` prints it.
search: unquoted args are AND-ed terms; a QUOTED arg is ONE phrase.
        `vv search a b` != `vv search "a b"`.
Global:  --vault PATH · --limit N (enumerators)        Help: vv --help
Every op logs {op, ms, out_bytes} to ~/.claude/metrics/vv.jsonl.
Exit: 0 ok · 1 not-found/usage · 3 stale hash or drifted plan · 4 pending journal (vv doctor)
"""
import sys, os, re, json, time, hashlib
# subprocess, glob, datetime are imported AT USE SITES: together they cost
# ~10 ms of startup and most commands touch none of them (Codex perf review
# 2026-08-27, findings 8-9; measured with -X importtime).

# normpath ONCE at the source: a non-normalised VV_VAULT ("…/vault//",
# "…/v/./") made the walk's paths and a normalised scope root disagree, so
# `orphans Sub` answered a silent zero
VAULT = os.path.normpath(os.environ.get("VV_VAULT") or os.path.expanduser("~/Documents/Obsidian Vault"))
VRUST = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vrust/target/release/vrust")
METRICS = os.path.expanduser("~/.claude/metrics/vv.jsonl")
SKIP_DIRS = {".git", ".obsidian", ".claude", ".trash", "graphify-out"}

_t0 = time.perf_counter()
_op = sys.argv[1] if len(sys.argv) > 1 else "?"
_sel = None  # selector kind ("id"|"preamble"|"title"|"sha8"|"prefix"), set by find_sec on a hit;
             # "flag" when read's --section/--hash spelling drove it, "bare"
             # when `read NOTE` asked for the whole note, and "today"|"eof" for
             # daily-append's landing spot, so the sink shows the SPELLING and
             # not only the tier that answered

_cf_bytes = 0  # counterfactual: what a whole-file read of the touched notes would cost

def _metrics_src():
    """Provenance label for this invocation, or None for ordinary usage.

    The pilot report has to answer "did a HUMAN-driven session use this", and a
    benchmark loop writes rows indistinguishable from an agent session. On
    2026-08-27 that made the report claim `adoption: 100%` over 118,726 ops of
    which 99% were our own benchmark traffic. Suppressing bench rows would hide
    the volume instead of explaining it, so they are MARKED and separated at
    read time.

    Sanitised hard: the native logger builds its JSON by string formatting, so
    an unescaped quote in this label would corrupt every subsequent row.
    """
    v = os.environ.get("VV_METRICS_SRC", "")
    v = "".join(c for c in v if c.isalnum() or c in "-_")[:24]
    return v or None


# Set by the native entry when it hands an invocation to python: the
# wall-clock nanosecond it started at. A row is then timed from there, so
# `ms` covers the native share and interpreter start-up as well. Only a
# plausible value is believed: digits, and no more than _HANDOFF_MAX_NS ago
# (a hand-off reaches this line within interpreter start-up; an older value
# was inherited from somewhere else).
_HANDOFF_MAX_NS = 60 * 10**9
_t0ns = os.environ.get("VV_NATIVE_T0_NS", "")
_NATIVE_T0_NS = int(_t0ns) if (_t0ns.isascii() and _t0ns.isdigit() and 16 <= len(_t0ns) <= 20) else 0
if not 0 <= time.time_ns() - _NATIVE_T0_NS <= _HANDOFF_MAX_NS:
    _NATIVE_T0_NS = 0
# The time before `_t0`: fixed once, from one wall-clock sample minus what
# the monotonic clock has already counted since `_t0`, and never negative.
# The rest of the row is monotonic, so a clock step cannot distort `ms`.
_PRE_MS = max(0.0, (time.time_ns() - _NATIVE_T0_NS) / 1e6 - (time.perf_counter() - _t0) * 1000) if _NATIVE_T0_NS else 0.0

def _elapsed_ms():
    return round(_PRE_MS + (time.perf_counter() - _t0) * 1000)

_ref_kind = None   # how the NOTE operand was addressed: "path" | "name" | "id"

def _log(out_bytes, exit_code=0, kind=None):
    # Test suites (VV_JOURNAL_ROOT) and explicit opt-out don't pollute the
    # day-to-day usage log the shadow pilot reads.
    if os.environ.get("VV_JOURNAL_ROOT") or os.environ.get("VV_NO_METRICS"):
        return
    try:
        import datetime
        rec = {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
               "op": _op, "ms": _elapsed_ms(),
               "out_bytes": out_bytes, "exit": exit_code,
               "ver": _version(), "engine": "python"}
        if _NATIVE_T0_NS:
            rec["fb"] = 1          # the native entry ran first and declined
        if _ref_kind:
            rec["ref"] = _ref_kind
        src = _metrics_src()
        if src:
            rec["src"] = src
        if kind:
            rec["kind"] = kind
        if _sel:
            rec["sel"] = _sel
        if _cf_bytes:
            rec["cf_bytes"] = _cf_bytes
        with open(METRICS, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass

_out_total = 0
def out(s=""):
    # Encoded bytes, not characters: cf_bytes comes from os.path.getsize, so
    # counting len(s) here would divide characters by bytes in the savings math.
    global _out_total
    _out_total += len(s.encode("utf-8")) + 1
    print(s)

_CTL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")   # incl. every lone surrogate (undecodable bytes, JSON \ud800)
# The suggestion line is the one newline the error grammar allows. Its marker
# is a NUL sentinel: neither argv nor a filename can carry NUL, so only code
# can introduce a second line — a token containing the literal text
# "\ndid you mean: " is escaped like any other newline.
_DYM = "\x00did you mean: "

def _esc(s):
    """Every control character (and the two Unicode line separators) escaped."""
    def esc(m):
        c = m.group()
        return {"\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(c, f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}")
    return _CTL.sub(esc, s)

def _neutralise(s):
    """A literal ` — next: ` inside message text is rewritten until none is
    left, so the separator die() appends is the only one on the line. To
    convergence, over the JOINED text: `str.replace` is non-overlapping and
    the separator overlaps itself (` — next: — next: `), and the suggestion
    line's own space can complete one across the join."""
    while " — next: " in s:
        s = s.replace(" — next: ", " —next: ")
    return s

def die(msg, code=1, nxt=None):
    """Errors are `kind: message — next: <command>`. The next step is an
    explicit argument — never parsed back out of the message — so no token
    that lands in the message can become the --jsonl envelope's `next` field.
    The message is escaped centrally: a caller or filesystem token reaches
    it through any of ~40 sites, and per-site sanitising missed three
    before the escaping was centralised."""
    msg = _neutralise("\ndid you mean: ".join(_esc(part) for part in msg.split(_DYM, 1)))
    nxt = _neutralise(_esc(nxt)) if nxt is not None else None
    if _JSONL:
        head, _, body = msg.partition(": ")
        wire = json.dumps({"kind": head.split("\n")[0], "message": body or msg,
                           "next": nxt or "", "exit": code}, ensure_ascii=False) + "\n"
    else:
        wire = msg + (f" — next: {nxt}" if nxt is not None else "") + "\n"
    sys.stderr.write(wire)
    first = msg.split("\n", 1)[0].split(" ", 1)[0]
    # Error text enters the caller's context too — bill the bytes actually
    # written (the JSONL envelope is longer than the plain line), never a zero.
    _log(_out_total + len(wire.encode("utf-8")), code,
         first[:-1] if first.endswith(":") else None)
    sys.exit(code)


def _native_argv_ok(args):
    """True when every argument can be given to the native binary. An operand
    python read with surrogate escapes (bytes that are not UTF-8) is one the
    binary declines, so this process answers such a call itself."""
    try:
        # the vault too: the binary takes it from VV_VAULT, and an
        # undecodable value there makes it fall back to its default vault
        for a in (*args, VAULT):
            a.encode("utf-8")
    except UnicodeEncodeError:
        return False
    # Operands here are literal text (a search term, a link needle), but the
    # binary parses its command line again: these would be read as global
    # flags or a help request there, and answered as something else.
    if any(a in ("--limit", "--vault", "--jsonl") for a in args) or args[:1] in (["--help"], ["-h"]):
        return False
    return True

def use_rust():
    """Engine selection: VV_ENGINE=rust|python forces a path (tests run the suite
    under BOTH so the fallback is never the untested one — sqlx's per-backend test
    matrix, adapted); unset = rust when built. Unknown values refuse loudly."""
    eng = os.environ.get("VV_ENGINE", "")
    if eng not in ("", "rust", "python"):
        die(f"engine: unknown VV_ENGINE '{eng}'", nxt="use rust|python or unset")
    if eng == "python":
        return False
    if eng == "rust" and not os.path.exists(VRUST):
        die("engine: VV_ENGINE=rust but the engine is not built", nxt="cd vrust && cargo build --release")
    return os.path.exists(VRUST)

_walk_errors = []   # directories os.walk could not read this invocation (rel paths)

def _walk_onerror(err):
    # os.walk skips an unreadable directory SILENTLY; a uniqueness claim over
    # the corpus (id-prefix resolution) is unprovable when that happens, so
    # the miss is recorded and the alias branch refuses.
    try:
        d = os.path.relpath(err.filename, VAULT)
    except (TypeError, ValueError):
        d = str(err.filename)
    if d not in _walk_errors:
        _walk_errors.append(d)

_walked = 0   # walks this process — a completeness probe reuses the last one

def md_files():
    global _walked
    # the list describes THIS walk: `batch` runs many ops in one process, and a
    # stale entry from an earlier op refused later resolutions
    _walk_errors.clear()
    _walked += 1
    for dirpath, dirs, names in os.walk(VAULT, onerror=_walk_onerror):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        for n in names:
            if n.endswith(".md"):
                yield os.path.join(dirpath, n)

_VAULT_REAL = os.path.realpath(VAULT)

def contain(path):
    """Resolve `path` and REFUSE anything outside the vault (abs paths, .. escape, symlink escape)."""
    full = path if os.path.isabs(path) else os.path.join(VAULT, path)
    real = os.path.realpath(full)
    if real != _VAULT_REAL and not real.startswith(_VAULT_REAL + os.sep):
        die(f"escape: path leaves the vault: {path}")
    return full

_cf_seen = set()

def _cf(fp):
    """Tally the counterfactual cost (whole-file bytes) of a resolved note.

    Once per note per invocation: a command that resolves the same path twice
    (move resolves in the wrapper and again in _do_relocate) would otherwise
    double-bill the baseline and flatter vv's savings. Chains across separate
    invocations still bill each one — the report treats this as a MODELLED
    workload figure, not an observed counterfactual.
    """
    global _cf_bytes
    try:
        real = os.path.realpath(fp)
        if real in _cf_seen:
            return fp
        _cf_seen.add(real)
        _cf_bytes += os.path.getsize(fp)
    except OSError:
        pass
    return fp

def resolve(ref):
    """Vault-relative path if it exists, else wikilink-style bare-name resolution.
    All paths are contained to the vault (no abs/.. escape)."""
    global _ref_kind
    fp = contain(ref)
    if os.path.isfile(fp):
        _ref_kind = _ref_kind or "path"
        return _cf(fp)
    # allow folder/Name (no .md) exact path resolution
    fp_md = contain(ref + ".md") if not ref.endswith(".md") else fp
    if os.path.isfile(fp_md):
        _ref_kind = _ref_kind or "path"
        return _cf(fp_md)
    want = (ref[:-3] if ref.endswith(".md") else ref).lower()
    # a dangling symlink is walk-visible but not a note: never a hit (the read
    # after it would raise, breaking the error contract)
    all_notes = [p for p in md_files() if os.path.isfile(p)]
    hits = _name_hits(want, all_notes)
    if not hits and want.startswith("#") and _ID_REF.fullmatch(want):
        # `#NNNNN` resolves exactly as `NNNNN` would once a literal `#NNNNN`
        # note has missed: exact path, exact basename, then the id rule — all
        # against THIS walk (a second walk could see a different tree)
        bare = ref[1:]
        for cand in (bare, bare + ".md"):
            fp_b = contain(cand)
            if os.path.isfile(fp_b):
                _ref_kind = _ref_kind or "path"
                return _cf(fp_b)
        want = want[1:]
        hits = _name_hits(want, all_notes)
    if len(hits) == 1:
        _ref_kind = _ref_kind or "name"
        return _cf(_contained(hits[0]))
    if not hits:
        idhit = _resolve_id_prefix(want, all_notes)
        if idhit:
            _ref_kind = _ref_kind or "id"
            return _cf(idhit)
        if _walk_errors:
            _incomplete(f"'{ref}' is absent")
        sugg = suggest_names(want, all_notes)
        extra = (_DYM + " | ".join(sugg)) if sugg else ""
        die(f"not-found: no note matches '{ref}'{extra}")
    die("ambiguous: " + " | ".join(os.path.relpath(h, VAULT) for h in sorted(hits)[:5]), nxt=f"vv resolve {_q(os.path.relpath(sorted(hits)[0], VAULT))}")

_WRITE_OPS = {"set", "unset", "append", "appendsec", "prepend", "patch", "rename", "move", "trash", "batch"}
_warned_incomplete = False

def _incomplete(claim):
    """An incomplete walk cannot prove a bare name or id unique (or absent):
    the unreadable directory may hold a second note. A WRITE through such a
    hit is refused; a READ answers the visible hit with a warning — the
    wrong note in a read is loud and recoverable, one unreadable directory
    turning every bare-name read into an outage is not. `batch` refuses because it captures each op's stderr and
    surfaces it only on a non-zero exit — a warning there would be swallowed."""
    global _out_total, _warned_incomplete
    where = ", ".join(_walk_errors[:3])
    if _op in _WRITE_OPS:
        die(f"refused: cannot prove {claim} — unreadable: {where}", nxt="vv doctor")
    if _warned_incomplete:
        return   # one warning per invocation: the id branch and the miss branch may both reach here
    _warned_incomplete = True
    # not routed through die() (the command still answers), so it is escaped,
    # enveloped under --jsonl, and billed the same way
    body = _neutralise(_esc(f"cannot prove {claim} — unreadable: {where}"))
    if _JSONL:
        wire = json.dumps({"kind": "warning", "message": body, "next": "vv doctor", "exit": 0}, ensure_ascii=False) + "\n"
    else:
        wire = f"warning: {body} — next: vv doctor\n"
    sys.stderr.write(wire)
    _out_total += len(wire.encode("utf-8"))

def _name_hits(want, all_notes):
    """Exact-basename matches from a completed walk (see _incomplete)."""
    hits = [p for p in all_notes if os.path.basename(p)[:-3].lower() == want]
    if hits and _walk_errors:
        _incomplete(f"'{want}' is unique")
    return hits

def _contained(p):
    """A note chosen from a directory WALK (not typed by the caller) gets the
    same containment as a typed path: a symlinked note whose target is
    outside the vault must never become a read or write target through a
    bare name or an id (the bare-name half was pre-existing). Mirrored in vrust readpath::resolve."""
    real = os.path.realpath(p)
    if real != _VAULT_REAL and not real.startswith(_VAULT_REAL + os.sep):
        die(f"escape: path leaves the vault: {rel(p)}")
    return p

# A bare ASCII-digit ref (optionally `#`-prefixed) names the UNIQUE note whose
# basename starts with `<digits> - ` — the `NNNNN - Title` work-item filename
# convention. Deterministic, never fuzzy: exact path and exact basename have
# already missed by the time this runs, the delimiter is literal (an en-dash,
# a missing space, or digits mid-name are not matches), and 2+ candidates
# refuse. It is a filename convention, not verified ticket identity: `[[24995]]`
# stays an unresolved LINK (link resolution never reads this). Motivated by
# one day's telemetry sink: 17 not-found rows, 9 of them in one second,
# from a `vv set <id> …` loop (`bench/pilot_report.py` re-derives it).
_ID_REF = re.compile(r"#?([0-9]+)")

def _resolve_id_prefix(want, all_notes):
    m = _ID_REF.fullmatch(want)
    if not m:
        return None
    digits = m.group(1)
    prefix = digits + " - "
    cands = sorted(p for p in all_notes if os.path.basename(p).startswith(prefix))
    if _walk_errors:
        # zero visible candidates is not "none": the unreadable directory may
        # hold the note (or a second one)
        _incomplete(f"id {digits} is unique")
    if not cands:
        return None
    if len(cands) > 1:
        die(f"ambiguous: {digits} matches {len(cands)} notes: "
            + " | ".join(rel(c) for c in cands[:5]), nxt=f"vv resolve {_q(rel(cands[0]))}")
    return _contained(cands[0])

def _q(s, placeholder="NOTE"):
    """A token interpolated into a RUNNABLE next step: shell-quoted, unless it
    carries a control character or the ` — next: ` separator — then the
    placeholder, because a next step that spans lines or re-splits is not a
    command an agent can copy. shlex is imported
    here, not at module level: ~0.4–0.9 ms on every invocation for an
    error-path-only helper (measured)."""
    if _CTL.search(s) or " — next: " in s:
        return placeholder
    import shlex
    return shlex.quote(s)

def _is_flag(tok):
    """`-h` is a flag spelling too: one predicate for the relocate tail, the
    operand slots, and the next-step interpolator, so they cannot disagree.
    A note whose name starts with `-` is spelled `./-name`.

    Whitespace disqualifies a token: no flag contains a space, but a markdown
    bullet does -- and `append NOTE SEC "- text"` read its own TEXT as a flag,
    which dropped it out of the suggested next step entirely. A `next:` line
    that quietly asks for something the caller did not is worse than no hint."""
    return tok.startswith("-") and len(tok) > 1 and not any(c.isspace() for c in tok)

def suggest_names(want, paths, n=3):
    """Suggestions for a failed name lookup, tiered like rustdoc search:
    substring match outranks edit-distance similarity. A path-qualified miss
    (Folder/Notte) is compared by its basename. Ties break lexicographically so
    filesystem iteration order never changes the output. Suggestion only —
    resolve never auto-picks a fuzzy match, because resolve feeds the write path
    (the id-prefix rule in _resolve_id_prefix is exact and unique, not fuzzy)."""
    import difflib
    want = want.rsplit("/", 1)[-1]
    by_name = {}
    for p in paths:
        by_name.setdefault(os.path.basename(p)[:-3], []).append(p)
    subs = sorted((nm for nm in by_name if want in nm.lower()), key=lambda s: (len(s), s))[:n]
    if len(subs) < n:
        lower = {nm.lower(): nm for nm in sorted(by_name)}
        close = difflib.get_close_matches(want, lower.keys(), n=n, cutoff=0.6)
        subs += [lower[c] for c in close if lower[c] not in subs]
    return subs[:n]

def rel(fp):
    return os.path.relpath(fp, VAULT)

# ---------- md structure (shared with vnote2, fence-aware) ----------
BOM = "﻿"

def fm_bounds(lines):
    """Index one past the closing '---' of frontmatter, or 0. Tolerates a leading BOM."""
    if not lines:
        return 0
    first = lines[0].lstrip(BOM).rstrip("\r")
    if first != "---":
        return 0
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r") == "---":
            return i + 1
    return 0  # unterminated: treat the whole file as body, never as frontmatter

def fence_mask(lines, start=0):
    """Line indices inside fenced blocks, per CommonMark:
    a fence closes only on its OWN marker character AND a run at least as long as the
    opener. So ```` ```` ```` is not closed by ``` — which is how nested code samples
    are written — and ``` is never closed by ~~~."""
    masked = set()
    marker = None      # (char, length)
    for i in range(start, len(lines)):
        l = lines[i].rstrip("\r")
        # indent is ASCII spaces only (CommonMark; also keeps the Rust engine's
        # byte-counting equivalent — NBSP/tab indent is not fence indent)
        m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", l)
        if marker is None:
            # CommonMark: a backtick fence's info string may not contain backticks —
            # ```code``` on one line is an inline span, not a fence (caught by the
            # expected-vector corpus + probed against Obsidian 2026-08-26)
            if m and (m.group(1)[0] == "~" or "`" not in m.group(2)):
                marker = (m.group(1)[0], len(m.group(1)))
                masked.add(i)
        else:
            masked.add(i)
            if m and m.group(1)[0] == marker[0] and len(m.group(1)) >= marker[1] \
                    and not m.group(2).strip():
                marker = None
    return masked

def parse(text):
    lines = text.split("\n")
    fm_end = fm_bounds(lines)
    fenced = set(range(fm_end))
    fenced |= fence_mask(lines, fm_end)
    heads = [(i, len(m.group(1)), m.group(2).strip())
             for i, l in enumerate(lines)
             if i not in fenced and (m := re.match(r"^(#{1,6})\s+(.*)$", l))]
    first = heads[0][0] if heads else len(lines)
    secs = [{"id": "H0", "level": 0, "title": "(preamble)", "start": 0, "end": first}]
    for j, (i, lvl, title) in enumerate(heads):
        end = heads[j + 1][0] if j + 1 < len(heads) else len(lines)
        secs.append({"id": f"H{j+1}", "level": lvl, "title": title, "start": i, "end": end})
    return lines, secs

def sec_text(lines, s):
    return "\n".join(lines[s["start"]:s["end"]])

def sha8(t):
    return hashlib.sha256(t.encode()).hexdigest()[:8]

def _sec_hint(sid):
    """The title a SEC operand is asking for: trimmed, and with a `#Heading` /
    `##Heading` spelling reduced to the heading text. One definition for the
    matcher and for the `ambiguous:` message it produces, which quote the same
    string and drifted apart while each stripped its own copy."""
    want = (sid or "").strip()
    if want.startswith("#"):
        want = want.lstrip("#").strip()
    return want


def find_sec(lines, secs, sid, ref, hash_only=False):
    """Resolve a section by id, and forgive the ways agents actually ask.

    A replay of 50 real sessions (2026-08-26) found section addressing was
    guessed wrong four distinct ways -- `--section H9`, `Note#Heading`, the
    heading TITLE instead of the id, and the outline's display label
    `(preamble)`. Every one was correctly refused, which is the tool being right
    and unhelpful at the same time: four different wrong guesses is an
    affordance problem, not four careless callers. Two more showed up in the
    weeks after: the outline's own content sha8 handed back as an address (the
    outline PRINTS it, so it reads like one) and a partial heading, typed when
    the real heading carries a parenthetical the caller did not memorise.

    Ids stay canonical and win outright; every other tier is accepted only when
    it is UNAMBIGUOUS, because duplicate headings are common in these notes and
    silently picking the first would be worse than refusing -- the resolver
    feeds the WRITE path, where the wrong section is a corrupted note.
    """
    global _sel
    sec, kind, matches = _match_sec(lines, secs, sid, hash_only=hash_only)
    if sec is not None:
        _sel = kind
        return sec
    if matches:
        want = _sec_hint(sid)
        ids = ", ".join(m["id"] for m in matches)
        if kind == "sha8":
            msg = f"{len(matches)} sections have content sha8 {want.lower()} ({ids})"
        elif kind == "prefix":
            msg = f"{len(matches)} sections match {want!r} ({ids})"
        else:
            msg = f"{len(matches)} sections are titled {want!r} ({ids})"
        die(f"ambiguous: {msg}", nxt=f"vv outline {_q(ref)}")
    die(f"not-found: no section {sid}", nxt=f"vv outline {_q(ref)}")

# A content sha8 is exactly what `vv outline` prints in its 5th column.
_SHA8_TOKEN = re.compile(r"[0-9a-fA-F]{8}")
# Below this a prefix selects almost anything, so it is never tried: a token
# that short falls through to `not-found:` rather than to a lottery.
_PREFIX_MIN = 3

def _match_sec(lines, secs, sid, hash_only=False):
    """The non-dying half of find_sec's matching, in one total order:
    id -> `(preamble)` alias -> exact title -> content sha8 -> unique prefix.

    Returns (sec, kind, matches). `sec` is the resolved section, or None.
    `kind` names the TIER that answered -- "id", "preamble", "title", "sha8" or
    "prefix" -- and is what find_sec records as the metrics row's selector, so
    the sink shows which spelling agents actually use. On a miss `sec` is None
    and `matches` holds the tier's hits: empty means nothing matched anywhere,
    and two or more means that tier was ambiguous, with `kind` naming it so the
    refusal can be worded for that tier without re-deriving the search.

    sha8 sits BELOW exact title deliberately: a heading that happens to be 8 hex
    characters is what someone typing those 8 characters means.

    `hash_only` collapses the order to the sha8 tier alone: `read --hash X`
    says the token is CONTENT, so the tiers that read it as a name are not the
    caller's meaning -- a section titled with 8 hex characters must not
    intercept a hash the caller took from the outline's 5th column.
    """
    want = _sec_hint(sid)
    if not hash_only:
        for s in secs:
            if s["id"] == sid:
                return s, "id", []
        if want.lower() in ("(preamble)", "preamble"):
            for s in secs:
                if s["title"] == "(preamble)" or s["id"] == "H0":
                    return s, "preamble", []
        matches = [s for s in secs if s["title"].strip().lower() == want.lower()]
        if matches:
            return (matches[0] if len(matches) == 1 else None), "title", matches
    if _SHA8_TOKEN.fullmatch(want):
        tok = want.lower()
        hits = [s for s in secs if sha8(sec_text(lines, s)) == tok]
        if hits:
            return (hits[0] if len(hits) == 1 else None), "sha8", hits
    if not hash_only and len(want) >= _PREFIX_MIN:
        hits = [s for s in secs if s["title"].strip().lower().startswith(want.lower())]
        if hits:
            # A caller who typed a whole word meant a whole word: among the
            # prefix hits, those where the token ENDS at a word break outrank
            # the ones that stop mid-word, so `Today` reaches `Today (Tuesday)`
            # even beside a `Today's plan`. `(` counts as a break because the
            # parenthetical is exactly what a caller leaves off. When the break
            # does not single one out, the refusal names every prefix hit --
            # narrowing the report to the break would hide the sections the
            # caller is actually choosing between.
            whole = [s for s in hits if _ends_at_break(s["title"].strip(), want)]
            if len(whole) == 1:
                return whole[0], "prefix", whole
            return (hits[0] if len(hits) == 1 else None), "prefix", hits
    return None, None, []

def _ends_at_break(title, want):
    """True when `want` stops at the end of `title` or at a word break in it.

    Measured on the FOLDED text, using the folded selector's length: the tier
    above matched case-insensitively, and a case fold can change the length of
    a string (a dotted capital I folds to two characters). Taking the offset
    from the original title at the raw selector's length then points at the
    wrong character, and two headings that fold to the same text stop being
    ambiguous -- one of them wins by an accident of encoding, on the resolver
    that feeds the write path.

    Sliced, not indexed: the native engine's `chars().nth(n)` is total, and an
    IndexError here where it returns None would be a parity break on exactly
    the inputs nobody tests."""
    t = title.lower()
    n = len(want.lower())
    return t[n:n + 1] in ("", " ", "(")

def split_fm(text):
    fm, body, _tail, _bom = split_fm_full(text)
    return fm, body

def split_fm_full(text):
    """(fm, body, tail, bom). tail = the newline after the closing '---', preserved verbatim.
    bom = a leading byte-order mark, preserved so writers can restore it.
    Unterminated frontmatter yields fm=None: the file is body-only, never half-parsed."""
    bom = BOM if text.startswith(BOM) else ""
    t = text[len(bom):]
    m = re.match(r"^---\r?\n(.*?)\r?\n---(\r?\n)?", t, re.S)
    if not m:
        return None, text, "", bom
    return m.group(1), t[m.end():], m.group(2) or "", bom

def fm_props(fm):
    props = {}
    if fm:
        list_key = None
        list_items = []
        for line in fm.splitlines():
            if (m := re.match(r"^(\w[\w-]*):\s*(.*)$", line)):
                if list_key is not None and list_items:
                    props[list_key] = ", ".join(list_items)
                key, raw_val = m.group(1), m.group(2)
                props[key] = raw_val.strip('"')
                if raw_val.strip() == "":
                    list_key = key
                    list_items = []
                else:
                    list_key = None
                    list_items = []
            elif list_key is not None:
                if (lm := re.match(r"^[ \t]+-[ \t]+(.*)$", line)):
                    item = lm.group(1).strip().strip('"')
                    if item:
                        list_items.append(item)
                elif line.strip() == "" or line.lstrip().startswith("#"):
                    continue
                else:
                    if list_items:
                        props[list_key] = ", ".join(list_items)
                    list_key = None
                    list_items = []
        if list_key is not None and list_items:
            props[list_key] = ", ".join(list_items)
    return props

def file_sig(fp):
    """Cheap identity of a file's current bytes, for lost-update detection.

    Obsidian is a SECOND WRITER: it is normally running with the vault open and
    saves buffers on its own schedule. Only `patch` was compare-and-swapped;
    set/unset/append/appendsec/daily-append were read-modify-write, so a save
    landing between our read and our write was silently overwritten (found
    2026-08-26 while surveying AFFiNE's CRDT model -- the "single-writer, CAS is
    enough" premise was simply wrong).

    mtime_ns + size, not a hash: the point is to detect a concurrent write in the
    millisecond window we actually opened, and re-hashing every file on every
    frontmatter flip would cost more than it protects.
    """
    try:
        st = os.stat(fp)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _read_strict(fp):
    """UTF-8 text or an exception (UnicodeDecodeError / PermissionError) —
    the corpus scans catch and record; single-note commands die through read_raw."""
    with open(fp, newline="", encoding="utf-8") as f:
        return f.read()

def read_raw(fp):
    try:
        return _read_strict(fp)
    except UnicodeDecodeError as e:
        die(f"utf8: {rel(fp)} is not valid UTF-8 ({e.reason} at byte {e.start}) — vv only edits UTF-8 notes", 5)
    except PermissionError as e:
        # a note we cannot read is a refusal in the error grammar, never a traceback
        die(f"refused: cannot read {rel(fp)} ({e.strerror})", nxt="vv doctor")

def _read_lossy(fp):
    """A corpus scan's read: decoding errors replaced, an unreadable note
    recorded as an unreadable path (the scan then warns or refuses through
    _incomplete like an unreadable directory) and skipped — never a
    traceback, never a silent omission."""
    try:
        with open(fp, errors="replace") as f:
            return f.read()
    except PermissionError:
        r = rel(fp)
        if r not in _walk_errors:
            _walk_errors.append(r)
        return None

def _elem_cr(lines, i):
    """Does element i of a split("\\n") list end its line with CRLF? The final
    element is unterminated by construction, so it never counts."""
    return i < len(lines) - 1 and lines[i].endswith("\r")

def _insert_cr(lines, at):
    """Terminator style for lines inserted before index `at`: the nearest
    terminated line above, else the nearest below, else LF."""
    last_term = len(lines) - 1            # elements with index < last_term are terminated
    above = min(at, last_term) - 1
    if above >= 0:
        return lines[above].endswith("\r")
    if at < last_term:
        return lines[at].endswith("\r")
    return False

def _last_eol(text):
    """The terminator of the last terminated line in `text`, else LF."""
    i = text.rfind("\n")
    if i < 0:
        return "\n"
    return "\r\n" if i > 0 and text[i - 1] == "\r" else "\n"

def _fm_parts(text):
    """Frontmatter as terminator-carrying pieces, or None when there is none:
    bom, eol1 (after the opening ---), fm_lines (split on \\n, elements keep
    their \\r), eol2 (before the closing ---), tail (after the closing ---),
    body. _fm_join(*parts) == text for any note that has frontmatter."""
    # An empty block (`---` then an exact `---` line) is frontmatter with no
    # lines: fm_lines == [] and eol2 == "". Checked before split_fm_full,
    # which would run on to a later `---` in the body.
    bom = BOM if text.startswith(BOM) else ""
    m = re.match(r"---(\r?\n)---(\r?\n|\Z)", text[len(bom):])
    if m:
        return bom, m.group(1), [], "", m.group(2), text[len(bom) + m.end():]
    fm, body, tail, bom = split_fm_full(text)
    if fm is None:
        return None
    head = text[:len(text) - len(body)]          # bom + --- + eol1 + fm + eol2 + --- + tail
    after_open = head[len(bom) + 3:]
    eol1 = "\r\n" if after_open.startswith("\r\n") else "\n"
    rest = after_open[len(eol1) + len(fm):]      # eol2 + --- + tail
    eol2 = rest[:len(rest) - 3 - len(tail)]
    return bom, eol1, fm.split("\n"), eol2, tail, body

def _fm_add(fm_lines, eol1, eol2, new_lines):
    """Append new_lines to a frontmatter block; returns (fm_lines, eol2).
    Elements keep their \\r; the last line's terminator is eol2."""
    if not fm_lines:                      # empty block: the block takes eol1's style
        cr = "\r" if eol1 == "\r\n" else ""
        return [l + cr for l in new_lines[:-1]] + [new_lines[-1]], eol1
    cr = "\r" if eol2 == "\r\n" else ""
    fm_lines[-1] += cr
    return fm_lines + [l + cr for l in new_lines[:-1]] + [new_lines[-1]], eol2

def _fm_join(bom, eol1, fm_lines, eol2, tail, body):
    return bom + "---" + eol1 + "\n".join(fm_lines) + eol2 + "---" + tail + body

def atomic_write(fp, content, expect_sig=None):
    # follow a symlink to its real target so we replace the file, not the link
    target = os.path.realpath(fp) if os.path.islink(fp) else fp
    if expect_sig is not None and file_sig(target) != expect_sig:
        # Same vocabulary as patch's stale-hash refusal: exit 3, re-read, retry.
        die(f"stale: {rel(target)} changed on disk since it was read "
            f"(Obsidian or another writer) — re-run the command", 3)
    d = os.path.dirname(target) or "."
    import tempfile as _tf
    fd, tmp = _tf.mkstemp(dir=d, prefix=".vv-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write(content)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def block_scalar_key(fm_lines, key):
    """True if `key` at column 0 has a block/flow value that spans continuation lines
    (a `>`/`|` scalar, or a following more-indented line). set/unset would orphan it."""
    for i, l in enumerate(fm_lines):
        if re.match(rf"^{re.escape(key)}:", l):
            val = l[len(key) + 1:].strip()
            if val in (">", "|", ">-", "|-", ">+", "|+", ""):
                nxt = fm_lines[i + 1] if i + 1 < len(fm_lines) else ""
                if nxt[:1] in (" ", "\t") or (val and val[0] in "|>"):
                    return True
            return False
    return False

def splice(lines, start, end, new_lines):
    """Replace lines[start:end] with `new_lines` (bare content, no line terminators)
    and return the file text.

    Bytes outside the replaced span are copied. Inside it, lines that match the
    old span's head or tail (compared without their \\r) keep their original
    bytes; the changed middle takes the terminator of the first changed original
    line, or of the nearest terminated neighbour when the span was empty. The
    file's EOF-newline property is preserved exactly as it was. `lines` is a
    split on "\\n", so a CRLF line carries a trailing "\\r" and a file ending in
    a newline has "" as its last element."""
    ended_with_newline = bool(lines) and lines[-1] == ""
    old = list(lines[start:end])
    body = [b.rstrip("\r") for b in new_lines]
    if end >= len(lines):
        # the replaced span reaches EOF: restore the file's original EOF-newline property
        if ended_with_newline:
            if not body or body[-1] != "":
                body.append("")
        elif body and body[-1] == "":
            body.pop()
    old_c = [o.rstrip("\r") for o in old]
    p = 0
    while p < len(old_c) and p < len(body) and old_c[p] == body[p]:
        p += 1
    s = 0
    while s < len(old_c) - p and s < len(body) - p and old_c[-1 - s] == body[-1 - s]:
        s += 1
    head = old[:p]
    tail = old[len(old) - s:] if s else []
    middle = body[p:len(body) - s]
    first = start + p
    if p < len(old_c) - s and first < len(lines) - 1:
        cr = _elem_cr(lines, first)              # first changed original line, itself terminated
    else:
        # pure insertion, or the change starts at the unterminated final line: neighbour rule
        cr = _insert_cr(lines, first)
    middle = [m + "\r" if cr else m for m in middle]
    merged = list(lines[:start]) + head + middle + tail + list(lines[end:])
    if middle and first == len(lines) and lines and lines[-1] != "" and not merged[first - 1].endswith("\r") \
            and _insert_cr(lines, len(lines) - 1):
        merged[first - 1] += "\r"                # the old unterminated final line is no longer last: terminate it
    if end >= len(lines) and not ended_with_newline and s == 0 and (middle or p < len(old)) \
            and merged and merged[-1].endswith("\r"):
        # The span reaches an unterminated EOF and no original tail is kept, so the final
        # element is now either a middle line (its \r was added above) or a kept line that
        # was terminated in the original (its \r was that terminator). Either way it is
        # unterminated now and must not end in \r. When nothing changed, the final element
        # is the original final line and its \r is content, so it is left alone.
        merged[-1] = merged[-1][:-1]
    return "\n".join(merged)

# ---------- commands ----------
def cmd_outline(ref):
    lines, secs = parse(read_raw(resolve(ref)))
    for s in secs:
        if s["start"] == s["end"]:
            continue  # empty preamble span — nothing addressable, and [] vs [""] must stay distinguishable
        t = sec_text(lines, s)
        # len(t.encode()): the B suffix is a UTF-8 byte count — len(t) is CHARS and
        # under-reported multibyte sections until 2026-08-27 (both engines agreed
        # on the same wrong number, so parity could not catch it; the Unicode
        # expected-vectors now do).
        out(f"{s['id']}\t{'#'*s['level'] or '-'}\t{s['title']}\t{len(t.encode('utf-8'))}B\t{sha8(t)}")

def _peel_read_flags(rest, ref):
    """read's optional tail as (sid, forced_hash).

    The SEC operand has three spellings -- positional, `--section X` and
    `--hash X` (each also in its `=` form) -- because the flag spellings are
    what callers reach for when the operand order is not in front of them, and
    refusing them on arity taught nothing. Exactly ONE selector may be given:
    two of them is a caller who means two different sections, and picking
    either would be a guess.

    `--hash` additionally asserts the token is a CONTENT hash, which is why it
    returns a flag rather than just a value: it turns off the tiers that would
    read those 8 characters as a name."""
    nxt = f"vv outline {_q(ref)}"
    sid, forced = None, False
    rest = list(rest)
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if name not in ("--section", "--hash"):
                die(f"usage: read has no {name}", nxt=nxt)
            want_hash = name == "--hash"
            bad_value = ("usage: --hash takes an 8-hex sha8" if want_hash
                         else "usage: --section takes a value")
            if not eq:
                if i + 1 >= len(rest):
                    die(bad_value, nxt=nxt)
                i += 1
                val = rest[i]
            if not val:
                die(bad_value, nxt=nxt)
            if want_hash and not _SHA8_TOKEN.fullmatch(val):
                die("usage: --hash takes an 8-hex sha8", nxt=nxt)
            if sid is not None:
                die("usage: read takes one section selector", nxt=nxt)
            sid, forced = val, want_hash
        else:
            if sid is not None:
                die("usage: read takes one section selector", nxt=nxt)
            sid = tok
        i += 1
    return sid, forced

def cmd_read(ref, *rest):
    global _sel
    sid, forced_hash = _peel_read_flags(rest, ref)
    if sid is None:
        # A bare note name is not a usage error: asking the read command for a
        # whole note means `show`, budget and continuation token included.
        #
        # The row keeps `op: read` and gains a selector kind of its own.
        # `cmd_append` relabels `_op` when it delegates because the DELEGATE is
        # the operation that happened -- an appendsec writes a section, and the
        # log has to name the write it performed. Nothing is written here: the
        # affordance being measured is which spelling callers reach for, so the
        # caller's own spelling is the answer, and `bare` lets the report count
        # the whole-note class apart from the section selectors.
        _sel = "bare"
        return cmd_show(ref)
    lines, secs = parse(read_raw(resolve(ref)))
    s = find_sec(lines, secs, sid, ref, hash_only=forced_hash)
    if any(t.startswith("--") for t in rest):
        # The sink's question is which SPELLING callers use, so a flag-driven
        # hit is its own selector kind rather than the tier that answered it.
        _sel = "flag"
    out(sec_text(lines, s))
    out(f"--sha8:{sha8(sec_text(lines, s))}")

def cmd_head(ref):
    fm, _ = split_fm(read_raw(resolve(ref)))
    out(fm if fm is not None else "(no frontmatter)")

def cmd_resolve(ref):
    out(rel(resolve(ref)))

def cmd_patch(ref, sid, expect):
    _dirty_gate()
    fp = resolve(ref)
    _sig = file_sig(fp)
    lines, secs = parse(read_raw(fp))
    s = find_sec(lines, secs, sid, ref)
    if s["id"] == "H0" and s["end"] > 0 and fm_bounds(lines) > 0:
        die("refused: H0 contains frontmatter", nxt="vv set/unset (patch would rewrite YAML as body)")
    cur = sec_text(lines, s)
    if sha8(cur) != expect:
        sys.stderr.write(f"stale: {sid} is {sha8(cur)}, expected {expect} — re-outline\n")
        _log(0, 3, "stale"); sys.exit(3)
    body = sys.stdin.read().replace("\r\n", "\n")
    if body.endswith("\n"):
        body = body[:-1]   # strip the one newline the caller's shell/`read` framing adds
    body_lines = [] if (body == "" and s["end"] == s["start"]) else body.split("\n")
    atomic_write(fp, splice(lines, s["start"], s["end"], body_lines), expect_sig=_sig)
    out(f"patched {sid} in {rel(fp)} ({len(cur.encode('utf-8'))}B -> {len(body.encode('utf-8'))}B)")

def cmd_appendsec(ref, sid, text, *, _expect_sig=None):
    """_expect_sig: a signature a CALLER already captured, for a dispatch that
    read the note before delegating here (`append NOTE SEC TEXT`). This
    Keyword-ONLY: `_check_arity` reads the arity off the code object, so a
    positional parameter here would advertise `appendsec takes 3-4 positional
    args` and let a fourth operand from the command line land in it.

    This function re-reads the note, so its own `file_sig` would be taken after any
    write that landed in the caller's window — and an id resolved before that
    write names a different section after it, because ids number every heading
    in document order. Threading the caller's signature through makes the
    resolve and the write one guarded snapshot: same bytes, or `stale:`."""
    _dirty_gate()
    fp = resolve(ref)
    _sig = file_sig(fp) if _expect_sig is None else _expect_sig
    lines, secs = parse(read_raw(fp))
    s = find_sec(lines, secs, sid, ref)
    ins = s["end"]
    while ins > s["start"] and lines[ins - 1].strip() == "":
        ins -= 1
    # the payload's own line breaks are normalised: each of its lines takes the chosen terminator
    atomic_write(fp, splice(lines, ins, ins, text.replace("\r\n", "\n").split("\n")), expect_sig=_sig)
    out(f"appended to {sid} in {rel(fp)}")

def cmd_append(ref, *rest):
    global _op
    # Ahead of both branches below: the 3-operand path used to resolve(ref)
    # and delegate to cmd_appendsec (whose own _dirty_gate() runs only after
    # a successful resolve) before this ran, so an unresolvable NOTE or SEC
    # reported `not-found:`/`ambiguous:` instead of `dirty:` even with a
    # pending journal blocking every write. A pending journal is exit 4
    # regardless of whether NOTE or SEC would otherwise resolve.
    _dirty_gate()
    if len(rest) == 2:
        # a 3rd operand is the section-append the agent meant, not a typo:
        # dispatch to appendsec when SEC resolves (uniquely or ambiguously —
        # ambiguous still delegates so appendsec's own `ambiguous:` refusal
        # fires, rather than duplicating it here)
        sid, text = rest
        fp = resolve(ref)
        # captured BEFORE the read this resolution is based on, and handed to
        # the delegated write: appendsec re-reads the note, and a heading
        # inserted in between renumbers the ids, so the id resolved here would
        # address a different section by the time it is written. One snapshot
        # guards both reads — the delegated write refuses `stale:` rather than
        # appending to whatever now carries that id.
        _sig = file_sig(fp)
        lines, secs = parse(read_raw(fp))
        sec, _kind, matches = _match_sec(lines, secs, sid)
        if sec is not None:
            _op = "appendsec"   # _op is read at argv time; the delegated write is an appendsec, and the log/metrics row should say so
            # the canonical id, not the caller's SEC spelling: `appended to H1`
            # is unambiguous even when the caller typed a title
            return cmd_appendsec(ref, sec["id"], text, _expect_sig=_sig)
        if matches:
            # ambiguous — delegate the ORIGINAL sid so appendsec's own
            # find_sec() re-derives the same title match and refuses
            # `ambiguous:` with it, rather than this call picking a winner
            _op = "appendsec"
            return cmd_appendsec(ref, sid, text, _expect_sig=_sig)
        die("usage: append takes 2 positional args, got 3 "
            "(TEXT is one argument; quote it; a section append is appendsec)",
            nxt=_next_from_table("append", [ref, sid, text]))
    # len(rest) is 1 here: _check_arity validates append's operand count to
    # (2, 3) at both dispatch sites (main()'s direct call, and batch's, which
    # excludes append entirely via _BATCH_READS) before cmd_append ever runs,
    # and the len(rest) == 2 branch above always returns or dies.
    text, = rest
    fp = resolve(ref)
    _sig = file_sig(fp)
    cur = read_raw(fp)
    eol = _last_eol(cur)
    text = text.replace("\r\n", "\n").replace("\n", eol)   # the payload's own line breaks take the chosen terminator
    atomic_write(fp, cur + ("" if cur.endswith("\n") or not cur else eol) + text + eol, expect_sig=_sig)
    out(f"appended to {rel(fp)}")

# Characters that are ALWAYS YAML indicators in first position.
# `-`, `?` and `:` are deliberately NOT here: they only indicate when followed by
# a space (or end of value). Treating them as unconditional indicators quoted
# `-1` into the STRING "-1" -- a silent type change, and a regression this
# function introduced rather than prevented (Codex review 2026-08-26).
_YAML_LEAD = set("[]{}#&*!|>'\"%@`,")


def _is_wellformed_quoted(v):
    """True only if v is a properly closed quoted scalar with no stray quote.

    The first version accepted anything that merely started and ended with the
    same quote, so `"a" junk"` was passed through as 'already quoted' and broke
    the whole block -- the exact failure this function exists to prevent.
    """
    if len(v) < 2 or v[0] != v[-1] or v[0] not in "\"'":
        return False
    q, inner = v[0], v[1:-1]
    if q == "'":
        return inner.count("'") % 2 == 0          # '' is the escape
    i = 0
    while i < len(inner):
        if inner[i] == "\\":
            i += 2
            continue
        if inner[i] == '"':
            return False                           # unescaped closing quote
        i += 1
    return True


def _is_balanced_flow(v):
    """True if v is a syntactically balanced flow collection ([...] / {...})."""
    if not v or v[0] not in "[{":
        return False
    pairs = {"]": "[", "}": "{"}
    stack = []
    for ch in v:
        if ch in "[{":
            stack.append(ch)
        elif ch in "]}":
            if not stack or stack.pop() != pairs[ch]:
                return False
    return not stack


def yaml_scalar(v):
    """Quote a frontmatter value when leaving it bare would produce invalid YAML.

    Found 2026-08-26, day one of the shadow pilot: `set description "vv pilot:
    live from ..."` wrote the colon-space bare, which makes the WHOLE
    frontmatter block unparseable -- Obsidian's metadataCache returned nothing
    for the note, silently dropping it out of every Bases view. Frontmatter is
    the vault's source of truth, so a malformed write is data loss that looks
    like success (exit 0, plausible output).

    Deliberately conservative in both directions: it must not emit invalid YAML,
    and it must not quote a value that was already fine -- over-quoting changes
    types (`-1` -> "-1") and churns notes on every write.
    """
    if not isinstance(v, str):
        return v
    if v == "":
        return '""'
    if _is_wellformed_quoted(v) or _is_balanced_flow(v):
        return v                       # already valid; leave the author's form
    needs = (": " in v or v.endswith(":") or " #" in v
             or v[0] in _YAML_LEAD or v != v.strip()
             or re.match(r"^[-?:](\s|$)", v)      # indicator only before a space
             or "\n" in v or "\r" in v or "\t" in v
             or any(ord(c) < 0x20 for c in v))
    if not needs:
        return v
    # Escape for a double-quoted scalar. \n and \r must become escapes, not raw
    # bytes: YAML folds a literal newline inside a quoted scalar to a space,
    # which would silently lose the line break.
    esc = (v.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return '"' + esc + '"'


# A KEY operand is written verbatim before `: `, so it must be a bare
# frontmatter key: no `=`, `:`, whitespace or control character, and no
# leading YAML indicator (`-` is also how a flag spelling arrives, `#` starts
# a comment, `[`/`{` a flow collection). `vv set T description="a b"
# updated=2026-10-31` took `description=a b` as the KEY and appended
# `description=a b: updated=2026-10-31` with exit 0 on both engines — two
# vault todos on 2026-10-31. Every key in the author's vault (197 distinct,
# 2026-11-02) is [A-Za-z0-9_.-]; non-ASCII letters stay valid. The native
# engine serves only an ASCII subset of this and falls back for the rest, so
# this predicate is the one authority.
_FM_KEY_BAD = re.compile(r"[=:\s\x00-\x1f\x7f-\x9f]|^[-?,\[\]{}#&*!|>'\"%@`]")

def _fm_key_ok(k):
    return bool(k) and not _FM_KEY_BAD.search(k)

def _next_set(args):
    """set's next step for an arity miss. A malformed KEY slot answers the help:
    a derived write (`set T a=1 'b=2 c=3'` joined the surplus into the junk
    key itself; later derivations dropped the caller's --vault or cut a VALUE)
    is a guess, and a wrong guess is a write."""
    if len(args) >= 2 and not _fm_key_ok(args[1]):
        return "vv set --help"
    return _next_from_table("set", args)

def cmd_set(ref, key, value):
    if not _fm_key_ok(key):
        # before the note resolves or the journal gate: a usage error is about
        # the command line, not the vault (the relocate-tail precedent)
        die(f"usage: set KEY must be a bare frontmatter key, got {_q(key, 'KEY')}"
            " (KEY and VALUE are separate arguments; one key per call)", nxt="vv set --help")
    _dirty_gate()
    value = yaml_scalar(value)
    fp = resolve(ref)
    _sig = file_sig(fp)
    text = read_raw(fp)
    parts = _fm_parts(text)
    if parts is None:
        bom = BOM if text.startswith(BOM) else ""
        first = text[len(bom):].split("\n", 1)[0]
        eol = "\r\n" if first.endswith("\r") and "\n" in text[len(bom):] else "\n"
        atomic_write(fp, bom + f"---{eol}{key}: {value}{eol}---{eol}" + text[len(bom):], expect_sig=_sig)
    else:
        bom, eol1, fm_lines, eol2, tail, body = parts
        if block_scalar_key([l.rstrip("\r") for l in fm_lines], key):
            die(f"refused: '{key}' has a multi-line/block value", nxt="edit the note directly (set would orphan continuation lines)")
        pat = re.compile(rf"^{re.escape(key)}:")
        hit = [i for i, l in enumerate(fm_lines) if pat.match(l)]
        if hit:
            i = hit[0]
            fm_lines[i] = f"{key}: {value}" + ("\r" if fm_lines[i].endswith("\r") else "")
        else:
            # the old last fm line gains a terminator in the fm block's own style; the new key is the new last line
            fm_lines, eol2 = _fm_add(fm_lines, eol1, eol2, [f"{key}: {value}"])
        atomic_write(fp, _fm_join(bom, eol1, fm_lines, eol2, tail, body), expect_sig=_sig)
    out(f"set {key}={value} in {rel(fp)}")

def cmd_unset(ref, key):
    _dirty_gate()
    fp = resolve(ref)
    _sig = file_sig(fp)
    text = read_raw(fp)
    parts = _fm_parts(text)
    if parts is None:
        die(f"not-found: no frontmatter in {rel(fp)}")
    bom, eol1, fm_lines, eol2, tail, body = parts
    if block_scalar_key([l.rstrip("\r") for l in fm_lines], key):
        die(f"refused: '{key}' has a multi-line/block value", nxt="edit the note directly (unset would orphan continuation lines)")
    pat = re.compile(rf"^{re.escape(key)}:")
    kept = [l for l in fm_lines if not pat.match(l)]
    if kept == fm_lines:
        die(f"not-found: no key {key} in {rel(fp)}")
    if kept and fm_lines[-1].startswith(f"{key}:"):
        # the removed line was the last fm line: the new last line's own terminator becomes
        # eol2. Otherwise the kept lines and eol2 are exactly as read.
        if kept[-1].endswith("\r"):
            eol2 = "\r\n"
            kept[-1] = kept[-1][:-1]
        else:
            eol2 = "\n"
    atomic_write(fp, _fm_join(bom, eol1, kept, eol2, tail, body), expect_sig=_sig)
    out(f"unset {key} in {rel(fp)}")

# Not settable as `new` properties: the usage placeholder, and the global flags
# main consumes before `new` sees them (a repeated `--vault` reached `new`).
_NEW_NOT_PROPERTY = {"key", "limit", "vault", "jsonl"}

def cmd_new(*args):
    # The flag IS the property name (`--status open`). Every malformed shape is
    # refused before anything is written: `--key description=x` wrote
    # `key: description=x` (the usage text's own placeholder became a
    # property), `--status=done` and a trailing `--status` raised
    # StopIteration, and an extra positional was silently dropped. Each
    # refusal answers the help, never a derived command: every derivation
    # tried had inputs where the suggested write differed from the caller's
    # intent. Values are written as given (yaml_scalar here would quote a
    # block-scalar header).
    path, template, kv = None, None, {}
    it = iter(args)
    for a in it:
        if a.startswith("--"):
            if a == "--template" or (_fm_key_ok(a[2:]) and a[2:] not in _NEW_NOT_PROPERTY):
                v = next(it, None)
                # a value with whitespace that starts with -- is a value, not a flag
                if v is None or (v.startswith("--") and _is_flag(v)):
                    die(f"usage: new flag {_q(a, 'FLAG')} needs a value", nxt="vv new --help")
                if a == "--template":
                    template = v
                else:
                    kv[a[2:]] = v
                continue
            die(f"usage: new takes --KEY VALUE (the flag is the property name), got {_q(a, 'FLAG')}",
                nxt="vv new --help")
        elif path is None:
            path = a
        else:
            die(f"usage: new takes PATH, got extra positional '{a}' (quote a multi-word PATH or VALUE)",
                nxt="vv new --help")
    if not path:
        die("usage: new PATH [--template NAME] [--KEY VALUE ...]")
    _dirty_gate()
    fp = contain(path if path.endswith(".md") else path + ".md")
    if os.path.exists(fp):
        die(f"exists: {rel(fp)}", nxt="pick another name or edit it")
    content = ""
    if template:
        import glob
        troot = os.path.join(VAULT, "Templates")
        hits = sorted(glob.glob(os.path.join(glob.escape(troot), "**", template + "*.md"), recursive=True))
        if not hits:
            die(f"not-found: no template matching '{template}' under Templates/")
        exact = [h for h in hits if os.path.basename(h)[:-3] == template]
        if len(exact) == 1:
            hits = exact  # an exact stem beats prefix ambiguity
        elif exact:
            # the same stem exists in more than one Templates/ subfolder — the
            # exact-match rule must not become a silent lexicographic pick
            names = " | ".join(os.path.relpath(h, os.path.join(VAULT, "Templates"))[:-3] for h in exact[:5])
            die(f"ambiguous: template '{template}' exists as {names}", nxt="vv templates")
        elif len(hits) > 1:
            # never silently take the first lexicographic hit (it did, until 2026-08-27)
            names = " | ".join(os.path.basename(h)[:-3] for h in hits[:5])
            die(f"ambiguous: template '{template}' matches {names}", nxt="vv templates")
        content = read_raw(hits[0])
    # a property is a line of the frontmatter, never of the body; keys are
    # applied one at a time against the current text
    if kv and _fm_parts(content) is None and content.lstrip(BOM).split("\n", 1)[0].rstrip("\r") == "---":
        # an opening `---` that never closes: there is no block to write a
        # property into, and stacking a second one above it leaves two
        die("refused: template frontmatter is unterminated (no closing ---)",
            nxt="fix the template, or create the note without --KEY flags")
    for k, v in kv.items():
        parts = _fm_parts(content)
        if parts is None:
            content = f"---\n{k}: {v}\n---\n" + content
            continue
        bom, eol1, fm_lines, eol2, tail, body = parts
        pat = re.compile(rf"^{re.escape(k)}:")
        hit = [i for i, l in enumerate(fm_lines) if pat.match(l)]
        if hit:
            i = hit[0]
            fm_lines[i] = f"{k}: {v}" + ("\r" if fm_lines[i].endswith("\r") else "")
        else:
            fm_lines, eol2 = _fm_add(fm_lines, eol1, eol2, [f"{k}: {v}"])
        content = _fm_join(bom, eol1, fm_lines, eol2, tail, body)
    d = os.path.dirname(fp)
    if d:
        os.makedirs(d, exist_ok=True)
    atomic_write(fp, content)
    out(f"created {rel(fp)}")

def bare_resolves(from_fp, tgt_fp, idx):
    """Does a bare [[basename]] written in from_fp resolve to tgt_fp? Obsidian's
    duplicate-basename rule, probed via metadataCache.getFirstLinkpathDest on the
    live vault (2026-08-26): (1) a candidate in the SAME FOLDER as the linking note
    wins; (2) otherwise the shortest vault-relative path wins; (3) an exact length
    tie is cache-insertion order in the app — unreproducible outside it, so vv uses
    lexicographic as its deterministic stand-in. Unique basenames trivially win."""
    base = os.path.basename(tgt_fp)[:-3].lower()
    cands = idx.get(base, [])
    if len(cands) <= 1:
        return True
    from_dir = os.path.dirname(os.path.abspath(from_fp))
    same_dir = [c for c in cands if os.path.dirname(os.path.abspath(c)) == from_dir]
    pool = same_dir or cands
    return min(pool, key=lambda p: (len(rel(p)), rel(p))) == tgt_fp

def link_matches(from_fp, kind, target, tgt_fp, tgt_base, tgt_rel_noext, idx):
    """THE definition of 'this link resolves to that note'. Used by backlinks,
    orphans, impact and rename so they can never disagree. idx = basename_index()."""
    t = target.strip().lower()
    if kind == "wiki":
        t_noext = t[:-3] if t.endswith(".md") else t
        # a token equal to the basename is a BARE link (winner rules apply) even
        # for a root-level note where basename == rel path — never a path form
        if t_noext == tgt_base:
            return bare_resolves(from_fp, tgt_fp, idx)
        return t_noext == tgt_rel_noext
    import urllib.parse
    dec = urllib.parse.unquote(target.strip())
    cand = os.path.normpath(os.path.join(os.path.dirname(from_fp), dec))
    return os.path.abspath(cand) == os.path.abspath(tgt_fp) or \
        os.path.normpath(os.path.join(VAULT, dec)) == tgt_fp

def cmd_backlinks(ref):
    fp = resolve(ref)
    tgt_base = os.path.basename(fp)[:-3].lower()
    tgt_rel_noext = rel(fp)[:-3].lower()
    idx = basename_index()
    hits = []
    for p, _i, kind, t in scan_links(needle=tgt_base):
        if p == fp or p in hits:
            continue
        if link_matches(p, kind, t, fp, tgt_base, tgt_rel_noext, idx):
            hits.append(p)
    _list_out([{"path": rel(p)} for p in sorted(hits)], len(hits), "backlinks", cmd="backlinks")

def cmd_links(ref):
    fp = resolve(ref)
    seen = []
    for _, kind, t in link_targets_in(read_raw(fp)):
        if kind == "wiki" and t not in seen:
            seen.append(t)
    _list_out([{"path": l} for l in seen], len(seen), "links", cmd="links")

def _scope(folder):
    """The resolved, vault-relative scope of a folder argument — "" for the
    vault root. One rule for board/props/orphans (the engines drifted on it
    three separate times before it was written down once):
      * contained (an escape dies here), and must be a directory (a FILE as a
        sync scope retired that file's own index row);
      * resolved, not lexical: `<in-vault symlink>/..` relpaths to "."
        lexically while its real root is a subfolder; an in-vault symlink
        resolves to its real folder;
      * "." (the root) is "" — no indexed path starts with "./", and a "."
        SYNC scope matched nothing, reparsed every note per call and never
        retired rows."""
    if not folder:
        return ""
    root = contain(folder)
    if not os.path.isdir(root):
        if os.path.exists(root):
            die(f"not-found: {folder} is a file, not a folder", nxt=f"vv outline {_q(folder)}")
        die(f"not-found: no such folder: {folder}")
    rel_ = os.path.relpath(os.path.realpath(root), _VAULT_REAL)
    return "" if rel_ == "." else _ondisk(rel_, folder)

def _ondisk(rel_, folder):
    """`rel_` (a realpath-resolved, vault-relative folder) respelled with each
    component's ON-DISK name. os.path.realpath is pure python and keeps the
    caller's spelling, so on a case- or normalization-insensitive filesystem
    (APFS default) `SUB` or an NFC `Café` resolves but names no walked path —
    every walk prunes and prefix-compares by the name the directory listing
    returns — and `orphans SUB` answered a silent 0 while `orphans
    GRAPHIFY-OUT` dodged the skip-dir refusal into the same silent 0. (The
    native engine's canonicalize is realpath(3), which on Darwin already
    answers the stored spelling.)
    The component is chosen by IDENTITY (samestat) among the directory's
    non-symlink entries: symlinks are skipped because realpath already
    resolved every one — an alias whose name merely casefolds equal to the
    real directory would otherwise win by listing order and undo that
    resolution. Candidates are narrowed first by NFC-casefold equality so an
    exact or case/normalization-variant hit costs one stat beyond the one
    directory read every call makes; only when that
    narrowing finds nothing is every entry stat-compared, so the narrowing
    can never mis-select (it is an unpinned optimisation: the identity pass
    behind it is what the tests pin). A component that vanished since _scope's isdir
    check, or one whose directory cannot be listed, is refused with the
    reason — never silently respelled to the caller's spelling."""
    import unicodedata
    def key(s):
        return unicodedata.normalize("NFC", s).casefold()
    def same(e, want):
        # os.stat(e.path), never e.stat(): on Windows DirEntry.stat() reports
        # st_ino == st_dev == 0, so samestat would be False for every entry and
        # every scoped command would die not-found on a folder that exists.
        try:
            return os.path.samestat(os.stat(e.path), want)
        except OSError:
            return False
    cur, out = _VAULT_REAL, []
    for c in rel_.split(os.sep):
        try:
            want = os.stat(os.path.join(cur, c))
            with os.scandir(cur) as it:
                ents = [e for e in it if not e.is_symlink()]
        except PermissionError:
            where = os.path.relpath(cur, _VAULT_REAL)
            die(f"refused: cannot read {where} while resolving {folder} (permission denied)")
        except OSError:
            die(f"not-found: no such folder: {folder}")
        hit = next((e for e in ents if key(e.name) == key(c) and same(e, want)), None) \
            or next((e for e in ents if same(e, want)), None)
        if hit is None:      # it stat'd but no listed entry IS it: it vanished mid-walk
            die(f"not-found: no such folder: {folder}")
        out.append(hit.name)
        cur = os.path.join(cur, hit.name)
    return os.sep.join(out)

def cmd_orphans(folder=""):
    # re-joined onto VAULT so the prefix compares against the walk's own
    # absolute paths even when VAULT itself is a symlink (same form as board)
    rroot = _scope(folder)
    if any(c.startswith(".") or c in SKIP_DIRS for c in rroot.split(os.sep) if c):
        # Notes under a skip dir — at ANY depth, since the walk prunes by name
        # at every level — are outside the link graph, so "orphans of
        # graphify-out" has no answer; a silent `(0 orphans)` is the wrong one.
        # The check runs on the RESOLVED, on-disk-spelled scope (a `..`, a
        # symlink or a case variant cannot dodge it).
        # board/props DO answer for an explicitly named skip dir.
        die(f"refused: {folder} is outside the link graph (a skip dir)", nxt=f"vv board {_q(folder, 'FOLDER')}")
    root = os.path.join(VAULT, rroot) if rroot else VAULT
    files = list(md_files())
    idx = basename_index()
    # a note is linked if ANY note resolves a link to it — using the SAME winner
    # rules as backlinks: a bare [[Dup]] rescues only the note it resolves to,
    # never every duplicate (they disagreed before 2026-08-26).
    import urllib.parse
    path_targets = set()
    bare_by_name = {}
    for p, _i, kind, t in scan_links():
        tl = t.strip().lower()
        if kind == "md":
            dec = urllib.parse.unquote(tl)
            dec = dec[:-3] if dec.endswith(".md") else dec
            path_targets.add(os.path.normpath(os.path.join(os.path.dirname(rel(p)), dec)).lower())
            path_targets.add(os.path.normpath(dec).lower())
            continue
        tl = tl[:-3] if tl.endswith(".md") else tl
        if "/" in tl:
            path_targets.add(tl)
        else:
            bare_by_name.setdefault(tl, []).append(p)
    entries = []
    for p in sorted(files):
        if not (p == root or p.startswith(root + os.sep) or not folder):
            continue
        base = os.path.basename(p)[:-3].lower()
        rel_noext = rel(p)[:-3].lower()
        linked = rel_noext in path_targets or \
            any(src != p and bare_resolves(src, p, idx) for src in bare_by_name.get(base, ()))
        if not linked:
            entries.append({"path": rel(p)})
    _list_out(entries, len(entries), "orphans", cmd="orphans")

def cmd_board(folder, *filters):
    # A filter without "=" used to reach dict() and die as a bare TRACEBACK:
    # exit 1, no usage line, no `next:`, and no metrics row (the traceback
    # bypasses the logger) — so the pilot sink holds ZERO occurrences and the
    # defect was found by probing, not by telemetry. (The 7 board usage rows
    # in the pilot week were the bare `vv board` arity error, already clean.)
    # Validate at the boundary, like arity. (An earlier version of this comment
    # claimed "exit 0"; that came from reading a pipe's exit status instead of
    # vv's — capture exit codes unpiped.)
    # `--KEY=VALUE` and `--KEY VALUE` are the same filter as `KEY=VALUE`; a flag
    # spelling must never become a literal "--KEY" key that matches nothing.
    norm = []
    it = iter(filters)
    for f in it:
        if f.startswith("--"):
            key, eq, val = f.lstrip("-").partition("=")
            if not eq:
                val = next(it, None)
                if val is None or val.startswith("--"):
                    die(f"usage: board filter {_q(f, 'KEY')} needs a value",
                        nxt=f"vv board {_q(folder, 'FOLDER')} {_q(key + '=VALUE', 'KEY=VALUE')}")
                if not key:
                    die(f"usage: board filters are KEY=VALUE, got {_q(f, 'KEY')}",
                        nxt=f"vv board {_q(folder, 'FOLDER')} KEY=VALUE")
            norm.append(f"{key}={val}")
        else:
            norm.append(f)
    bad = [f for f in norm if "=" not in f]
    if bad:
        die(f"usage: board filters are KEY=VALUE, got {_q(bad[0], 'KEY')}",
            nxt=f"vv board {_q(folder, 'FOLDER')} {_q(bad[0] + '=VALUE', 'KEY=VALUE')}")
    want = dict(f.split("=", 1) for f in norm)
    # `board .` / `board ""` returned ZERO rows on the indexed path while the
    # walk and the native engine returned every note — see _scope for the
    # rule that fixed it for every sibling.
    rroot = _scope(folder or ".")
    rows = []
    h = index_handle(scope=rroot or None)
    if h is not None:
        for rp, props in h.props():
            if rroot and not (rp == rroot or rp.startswith(rroot + os.sep)):
                continue
            if all(props.get(k) == v for k, v in want.items()):
                rows.append((os.path.basename(rp)[:-3], props.get("status", "-"),
                             props.get("type", "-")))
        rows.sort()
    else:
        for p_ in _walk_scope(rroot):      # same prune rules as the index and the native walk
            n = os.path.basename(p_)
            _t = _read_lossy(p_)
            if _t is None:
                continue
            fm, _ = split_fm(_t)
            props = fm_props(fm)
            if all(props.get(k) == v for k, v in want.items()):
                rows.append((n[:-3], props.get("status", "-"), props.get("type", "-")))
        rows.sort()   # deterministic + identical to the indexed path on nested
        # folders (they disagreed in walk order until 2026-08-27 — caught by the
        # native-port fixture suite, a latent inconsistency from the index change)
    if _walk_errors:
        _incomplete("the corpus is complete")
    _list_out([{"name": n_, "status": s_, "type": ty} for n_, s_, ty in rows],
              len(rows), "notes", cmd="board",
              fmt=lambda r: f"{r['status']}\t{r['type']}\t{r['name']}")

def cmd_tags(*args):
    from collections import Counter
    c = Counter()
    h = index_handle()
    rows = h.props() if h is not None else (
        (rel(p), fm_props(split_fm((_read_lossy(p) or ""))[0]))
        for p in sorted(md_files()))
    for _rp, props in rows:
        t = props.get("tags", "")
        for tag in re.findall(r"[\w/-]+", t):
            c[tag] += 1
    counted = "--counts" in args
    entries = [{"tag": tag, "count": n}
               for tag, n in c.most_common(40 if counted else 9999)]
    if _walk_errors:
        _incomplete("the corpus is complete")
    _list_out(entries, len(c), "tags", cmd="tags",
              fmt=(lambda r: f"{r['count']}\t{r['tag']}") if counted else (lambda r: r["tag"]))

def _walk_scope(rroot):
    """Notes under an explicit scope, walked FROM that root — the way board's
    walk, the index's scoped sync and the native engine all do it. Filtering
    md_files() by prefix instead pruned a SKIP_DIRS member named explicitly
    as the scope (`props KEY graphify-out` → 0 on the walk arm, 1 on the
    indexed and native arms)."""
    root = os.path.join(VAULT, rroot) if rroot else VAULT
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        for n in sorted(names):
            if n.endswith(".md"):
                yield os.path.join(dirpath, n)

def cmd_props(key, folder=""):
    rroot = _scope(folder)      # "" = whole vault; a FILE or a missing folder dies here
    from collections import Counter
    c = Counter()
    h = index_handle(scope=rroot or None)
    rows = h.props() if h is not None else (
        (rel(p), fm_props(split_fm((_read_lossy(p) or ""))[0]))
        for p in sorted(_walk_scope(rroot)))
    for rp, props in rows:
        if rroot and not (rp == rroot or rp.startswith(rroot + os.sep)):
            continue
        v = props.get(key)
        if v:
            c[v] += 1
    entries = [{"value": v, "count": n} for v, n in c.most_common()]
    if _walk_errors:
        _incomplete("the corpus is complete")
    _list_out(entries, sum(c.values()), f"notes with {key}", cmd="props",
              fmt=lambda r: f"{r['count']}\t{r['value']}")

_NATIVE_INT_MAX = 10**18 - 1    # the largest --k/--w both engines accept

def _parse_search_args(args):
    # a global --limit (stripped in main) acts as --k unless --k is explicit —
    # accepting the flag and silently ignoring it would be agent-hostile
    k, w, files_only, terms = (_LIMIT or 5), 500, False, []
    it = iter(args)
    for a in it:
        if a in ("--k", "--w"):
            v = next(it, None)
            # one spelling both engines parse alike: an optional `+`, then
            # ASCII digits whose value has at most 18 significant digits
            # (fits the native integer; leading zeros never reach int())
            if v is None or not re.fullmatch(r"\+?0*[0-9]{1,18}", v):
                die(f"usage: search {a} takes a non-negative integer of at most 18 digits, got {_q(v, 'N') if v is not None else 'nothing'}",
                    nxt="vv search --help")
            n = int(v.lstrip("+").lstrip("0") or "0")
            if a == "--k": k = n
            else: w = n
        elif a == "--files": files_only = True
        else: terms.append(a.lower())
    return k, w, files_only, terms


def _search_hits(terms, w):
    """Rank notes for TERMS. Shared by the python engine and the zero-hit hint.

    ranking (adapted from rustdoc search; IDENTICAL in the rust engine):
      term with "/"  -> path filter: must be a substring of the vault-relative path
      other terms    -> match in the note NAME (+500) and/or content (+1 per hit);
                        every term must match somewhere
    so a note NAMED after the query outranks a long note that merely mentions it.
    ties: shorter path first, then lexicographic — deterministic across engines.
    """
    path_terms = [t for t in terms if "/" in t]
    body_terms = [t for t in terms if "/" not in t]
    hits = []
    for p in md_files():
        r_ = rel(p)
        if r_.startswith("Sandbox/") or (os.sep + "Sandbox" + os.sep) in p:
            continue  # parity with the rust engine: Sandbox excluded at ANY depth
        rl = r_.lower()
        if not all(t in rl for t in path_terms):
            continue
        try:
            text = _read_lossy(p)
            if text is None:
                continue
        except OSError:
            continue
        low = text.lower()
        base = os.path.basename(r_)[:-3].lower()
        score, pos, ok = 0, -1, True
        for t in body_terms:
            in_name = t in base
            cnt = low.count(t)
            if not in_name and cnt == 0:
                ok = False
                break
            score += (500 if in_name else 0) + cnt
            if cnt:
                fp_ = low.find(t)
                pos = fp_ if pos < 0 else min(pos, fp_)
        if not ok:
            continue
        start = max(0, pos - w // 4) if pos >= 0 else 0   # name-only match: head of note
        hits.append((score, r_, text[start:start + w].replace("\n", " ¶ ")))
    hits.sort(key=lambda h: (-h[0], len(h[1]), h[1]))
    return hits


def _phrase_hint(terms):
    """Zero hits + a quoted multi-word arg: say whether the words match unquoted.

    A quoted arg is ONE phrase, so `vv search "a b c"` asks for a literal
    substring while `vv search a b c` AND-s three terms. Both print
    "(0 of 0 matches)" on failure, which makes a shell-quoting slip
    indistinguishable from a genuine true negative — the tool reports silence
    either way and the caller reads it as "the vault has nothing". That is the
    fail-closed rule from Knowledge/Instruments must fail closed.md applied to a
    query surface: when the split terms DO co-occur, say so instead.

    Returns None when the distinction cannot arise (no multi-word arg) or when
    splitting changes nothing (the words genuinely appear nowhere together).
    """
    if not any(len(t.split()) > 1 for t in terms):
        return None
    split = [w_ for t in terms for w_ in t.split()]
    if len(split) == len(terms):
        return None
    # Count the split-term matches with the rust engine when it is built: this
    # is a SECOND full-vault search, and on the pure python scanner it made a
    # zero-hit multi-word query ~230 ms against ~36 ms for a hit — the hint cost
    # 6x the search it was explaining. VV_FROM_PY stops the engine handing back.
    n = None
    if use_rust() and _native_argv_ok(split):
        import subprocess
        try:
            r = subprocess.run([VRUST, "search", *split, "--k", "0", "--w", "1"],
                               capture_output=True, text=True,
                               env=dict(os.environ, VV_FROM_PY=str(os.getpid())), timeout=60)
            if r.returncode == 0:
                m = re.search(r"\(\d+ of (\d+) matches\)", r.stdout)
                if m:
                    n = int(m.group(1))
        except (OSError, subprocess.SubprocessError):
            n = None
    if n is None:
        n = len(_search_hits(split, 1))
    if not n:
        return None
    return ("hint: matched as ONE phrase. Those words as separate terms match "
            f"{n} note{'s' if n != 1 else ''} — retry unquoted: "
            f"vv search {' '.join(split)}")


def cmd_search(*args):
    k, w, files_only, terms = _parse_search_args(args)
    if _JSONL:
        # python owns the schema: never shell to the engine here (the child
        # would treat the query as plain text search and return TSV).
        if not terms:
            die("usage: search needs a query", nxt="vv search <terms> [--k N] [--w CHARS]")
        hits = _search_hits(terms, w)
        rows = [{"path": r_, "score": s_} if files_only
                else {"path": r_, "score": s_, "snippet": sn}
                for s_, r_, sn in hits[:k]]
        _list_out(rows, len(hits), "matches", cmd="search")
        return
    if use_rust() and terms and _NATIVE_T0_NS and os.environ.get("VV_NATIVE_ZERO") == str(os.getppid()):
        # the native entry already scanned and found nothing; it handed off
        # only for the phrase hint, so do not scan again to rediscover the zero
        out("(0 of 0 matches)")
        h = _phrase_hint(terms)
        if h: out(h)
        return
    # an empty query is refused below, by this process: the binary would
    # have to hand that refusal back, which it never does for its caller
    if use_rust() and terms and _native_argv_ok(args):
        import subprocess
        # VV_FROM_PY (our pid: the binary believes it only from its parent)
        # tells the engine that PYTHON is the orchestrator here, so
        # the zero-hit phrase hint below is ours to add. Without it the engine
        # hands off to python itself on zero hits and the hint prints TWICE.
        env = dict(os.environ, VV_FROM_PY=str(os.getpid()))
        # k already folds in an explicit --k OR the globally-stripped --limit;
        # re-state it for the child, which never saw the stripped flag. A
        # duplicate --k is harmless (same value, last-wins parse).
        # clamped to what the native parser accepts: a global --limit has no
        # digit bound of its own, and no vault holds 10**18 notes
        r = subprocess.run([VRUST, "search", *args, "--k", str(min(k, _NATIVE_INT_MAX))],
                           capture_output=True, text=True, env=env)
        sys.stdout.write(r.stdout); sys.stderr.write(r.stderr)
        global _out_total
        _out_total += len(r.stdout.encode("utf-8"))
        if r.returncode == 0 and "of 0 matches)" in r.stdout:
            h = _phrase_hint(terms)
            if h: out(h)
        _log(_out_total, r.returncode); sys.exit(r.returncode)
    if not terms:
        die("usage: search needs a query", nxt="vv search <terms> [--k N] [--w CHARS]")
    hits = _search_hits(terms, w)
    if files_only:
        # --files: matching paths only, same ranking, same trailer — the
        # cheapest possible answer for "what should I read next".
        for _score, r_, _snip in hits[:k]:
            out(r_)
    else:
        for score, r_, snip in hits[:k]:
            out(f"== {r_} (score {score})\n{snip}\n")
    out(f"({min(len(hits), k)} of {len(hits)} matches)")
    if not hits:
        h = _phrase_hint(terms)
        if h: out(h)


def cmd_daily_append(text):
    global _sel
    _dirty_gate()
    import datetime, glob
    # VV_TODAY is a test-only override — real callers always hit date.today();
    # nothing but the suite ever sets it.
    today = os.environ.get("VV_TODAY") or datetime.date.today().isoformat()
    sd = os.path.join(VAULT, "Standups")
    if os.path.isdir(sd) and not os.access(sd, os.R_OK):
        # glob swallows EACCES and would report a false absence — and the
        # next step would create a duplicate of a note that exists
        die("refused: cannot prove today's standup is absent — unreadable: Standups", nxt="vv doctor")
    hits = sorted(glob.glob(os.path.join(glob.escape(sd), f"*{today}*.md")))
    if not hits:
        die(f"not-found: no standup note for {today} under Standups/",
            nxt=f"vv new {_q(f'Standups/Standup {today}')} --template 'Daily Standup'")
    if len(hits) > 1:
        die(f"ambiguous: {len(hits)} standup notes for {today}", nxt=f"vv search {today} --files")
    fp = hits[0]
    # Three defects lived in this one line (Codex review 2026-08-26), and this is
    # the most-used writer in the tool:
    #   1. no CAS -- the "every writer is guarded" claim skipped daily-append;
    #   2. plain open() translates newlines, so appending to a CRLF standup
    #      rewrote the WHOLE note as LF while reporting a one-line append;
    #   3. a non-UTF-8 note raised a traceback instead of the documented exit 5.
    # read_raw + file_sig fixes all three by using the same path as every other
    # writer, which is the actual lesson.
    _sig = file_sig(fp)
    cur = read_raw(fp)
    eol = _last_eol(cur)
    lines, secs = parse(cur)
    # "Today" as a whole word or immediately followed by "(" — never a false
    # hit on e.g. "Today's Focus" as a differently-shaped heading, and never
    # a level-3+ heading nested under something else entirely.
    todays = [s for s in secs if s["level"] == 2 and re.match(r"(?i)today(\s*\(|$)", s["title"].strip())]
    if len(todays) > 1:
        die(f"ambiguous: {len(todays)} Today sections ({', '.join(s['id'] for s in todays)})",
            nxt=f"vv outline {_q(rel(fp))}")
    if todays:
        s = todays[0]
        # the Today block runs to the next heading of level <= 2 (its own
        # H3 sub-bullets stay inside it), not the next heading of any level
        nxt = next((t["start"] for t in secs if t["start"] > s["start"] and 0 < t["level"] <= 2), len(lines))
        ins = nxt
        while ins > s["start"] and lines[ins - 1].strip() == "":
            ins -= 1
        atomic_write(fp, splice(lines, ins, ins, text.replace("\r\n", "\n").split("\n")), expect_sig=_sig)
        # sid/title come from the note under our own heading regex, not from
        # caller input, so this is printed raw like appendsec's `sid` — there
        # is no stdout escaper in this codebase (die()'s _esc is stderr-only).
        _sel = "today"
        out(f"appended to {s['id']} ({s['title']}) in {rel(fp)}")
        return
    sep = "" if cur.endswith(("\n", "\r\n")) or not cur else eol
    text = text.replace("\r\n", "\n").replace("\n", eol)   # the payload's own line breaks take the chosen terminator
    atomic_write(fp, cur + sep + text + eol, expect_sig=_sig)
    _sel = "eof"
    out(f"appended to {rel(fp)} (no Today section — appended at end)")

# ================= v1.5: show / deadends / impact / rename / move / lint / doctor =================

# VV_JOURNAL_ROOT: test suites point this at a tempdir so they can never touch
# (or worse, delete) real pending recovery journals
JOURNAL_ROOT = os.environ.get("VV_JOURNAL_ROOT") or os.path.expanduser("~/.cache/vv/journals")

def masked_lines(text):
    """ONE state walk over the note for link scanning: returns (lines, fenced_line_set,
    comment_spans_per_line). Precedence probed against Obsidian 2026-08-26:
    an OPEN html comment owns its lines — a fence marker inside it is literal text
    and the comment still closes at the next --> — while a fence keeps <!-- literal.
    Obsidian's own %% comments are NOT masked (their links index). Frontmatter is
    never fenced (`related:` links are real) but may hold comment markers.
    The closer/opener search runs on inline-code-stripped text (a backticked -->
    does not close — observable-equivalent to the app). parse()/sections keep the
    independent fence_mask: section addressing must not shift under comment rules."""
    lines = text.split("\n")
    fm_end = fm_bounds(lines)
    fenced, cspans = set(), {}
    marker = None        # (char, length) of an open fence
    in_comment = False
    for i, l in enumerate(lines):
        ls = l.rstrip("\r")
        cur, pos = [], 0
        if in_comment:
            scan = strip_inline_code(ls)
            end = scan.find("-->")
            if end == -1:
                cspans[i] = [(0, len(ls))]
                continue
            cur.append((0, end + 3))
            pos = end + 3
            in_comment = False
            # a line where a comment just closed can never open a fence (a fence
            # needs the line start; the --> prefix disqualifies it)
        else:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", ls) if i >= fm_end else None
            if marker is None:
                # backtick fence info strings may not contain backticks (CommonMark)
                if m and (m.group(1)[0] == "~" or "`" not in m.group(2)):
                    marker = (m.group(1)[0], len(m.group(1)))
                    fenced.add(i)
                    continue
            else:
                fenced.add(i)
                if m and m.group(1)[0] == marker[0] and len(m.group(1)) >= marker[1] \
                        and not m.group(2).strip():
                    marker = None
                continue
            scan = strip_inline_code(ls)
        while True:
            s = scan.find("<!--", pos)
            if s == -1:
                break
            e = scan.find("-->", s + 4)
            if e == -1:
                cur.append((s, len(ls)))
                in_comment = True
                break
            cur.append((s, e + 3))
            pos = e + 3
        if cur:
            cspans[i] = cur
    return lines, fenced, cspans

def scan_links(needle=None):
    """Yield (abs_path, line_idx0, kind, target) for every active link in the vault.

    Uses the Rust engine when present (it does the I/O and lexing; ~2x faster), else the
    Python scanner. Both are held to byte-identical output by tests/test_engine_parity.py —
    the SEMANTICS (ambiguity, .md equivalence, relative resolution) stay here in Python so
    there is only ever one definition of what a link MEANS.

    `needle` prefilters wiki targets by substring (case-insensitive); markdown links are
    always yielded because percent-encoding hides names from a substring filter.
    """
    h = index_handle()
    if h is not None:
        yield from h.links(needle)
        return
    if use_rust() and _native_argv_ok([needle or ""]):
        cmd = [VRUST, "linkscan"] + (["--grep", needle] if needle else [])
        import subprocess
        r = subprocess.run(cmd, capture_output=True, text=True,
                           env=dict(os.environ, VV_FROM_PY=str(os.getpid())))
        if r.returncode == 0:
            for line in r.stdout.split("\n"):
                if not line:
                    continue
                rel_, ln, kind, tgt = line.split("\t", 3)
                if kind == "u":
                    # the native scan could not read this note: incomplete evidence
                    if rel_ not in _walk_errors:
                        _walk_errors.append(rel_)
                    continue
                yield os.path.join(VAULT, rel_), int(ln) - 1, ("wiki" if kind == "w" else "md"), tgt
            if _walk_errors:
                _incomplete("the link graph is complete")
            return
    n = needle.lower() if needle else None
    for p in md_files():
        try:
            text = _read_strict(p)
        except UnicodeDecodeError:
            # non-UTF-8: the link grammar is ASCII-delimited, so a lossy decode
            # still finds every link (a target carrying the bad bytes can never
            # equal a UTF-8 note name). The note is scanned, not skipped and
            # not treated as unreadable — one Latin-1 stray must not refuse
            # every relocation in the vault. A relocation
            # that would have to REWRITE it is refused at plan time (utf8:, 5).
            text = _read_lossy(p)
        except PermissionError:
            # unreadable: the walk is incomplete for the link graph — a rename
            # over it would rewrite half the backlinks and verify "clean"
            # Recorded silently; judged after the scan.
            r = rel(p)
            if r not in _walk_errors:
                _walk_errors.append(r)
            continue
        for i, kind, tgt in link_targets_in(text):
            if n and kind == "wiki" and n not in tgt.lower():
                continue
            yield p, i, kind, tgt
    if _walk_errors:
        _incomplete("the link graph is complete")

def code_spans(line):
    """(start, end) of inline code spans, CommonMark-style: a run of N backticks is
    closed only by a run of EXACTLY N. A longer run is skipped WHOLE — its tail is
    never a closer (the old find()-based search accepted one; caught by review
    2026-08-26). Mirrors the Rust engine's loop shape exactly."""
    spans = []
    i, L = 0, len(line)
    while i < L:
        if line[i] == "`":
            n = 0
            while i + n < L and line[i + n] == "`":
                n += 1
            j = i + n
            close = None
            while j < L:
                if line[j] == "`":
                    m = 0
                    while j + m < L and line[j + m] == "`":
                        m += 1
                    if m == n:
                        close = j
                        break
                    j += m
                else:
                    j += 1
            if close is not None:
                spans.append((i, close + n))
                i = close + n
            else:
                i += n
            continue
        i += 1
    return spans

def strip_inline_code(line):
    masked = list(line)
    for a, b in code_spans(line):
        for k in range(a, b):
            masked[k] = "\0"
    return "".join(masked)

# alias may contain single ] chars (only ]] terminates — probed against Obsidian's
# metadataCache 2026-08-26: [[Note|a]b]] links Note, display "a]b").
# md-link: a ] that is itself preceded by ] is a wikilink closer, never [text]( —
# the lookbehind mirrors the Rust engine's skip-past-]] behavior.
LINK_RE = re.compile(r"(!?\[\[)([^\]|#]+)((?:#[^\]|]*)?(?:\|(?:\](?!\])|[^\]])*)?)(\]\])")
MDLINK_RE = re.compile(r"((?<!\])\]\()([^)\s]+\.md)(\))")

def wiki_target(m):
    """Target of a LINK_RE match. Backslash semantics probed against Obsidian's
    metadataCache 2026-08-26: exactly ONE trailing backslash is consumed at a
    boundary — [[Note\\|alias]] escapes the alias pipe, and a stray [[Note\\]]
    resolves to Note. A SECOND backslash stays in the target ([[N\\\\|a]] targets
    'N\\'), which resolves to nothing in the app since backslash is illegal in note
    names — so it naturally matches no note here either. Returns (target,
    escaped_pipe) so rewriters can re-emit the pipe escape."""
    t = m.group(2).strip()
    esc = t.endswith("\\") and m.group(3).startswith("|")
    if t.endswith("\\"):
        t = t[:-1].rstrip()
    return t, esc

def link_targets_in(text):
    """Yield (line_idx, kind, target) for active links; fenced lines, inline code
    and HTML comments excluded. A link that OVERLAPS a comment span at any point
    (not just its start) is inert — [[A <!-- x --> B]] is not a link. Empty targets
    ([[ ]], [[\\]]) are skipped, mirroring the Rust engine."""
    lines, fenced, cmask = masked_lines(text)
    for i, l in enumerate(lines):
        if i in fenced:
            continue
        scan = strip_inline_code(l)
        spans = cmask.get(i, [])
        def target_clear(m):
            # only the TARGET decides: a comment overlapping the alias leaves the
            # link real ([[N|a <!-- x --> b]] links N, probed 2026-08-26); one
            # overlapping the target does not. Same rule as the Rust engine's
            # NUL-in-target check.
            a2, b2 = m.start(2), m.end(2)
            return not any(a < b2 and a2 < b for a, b in spans)
        for m in LINK_RE.finditer(scan):
            t = wiki_target(m)[0]
            # "\0" in target = it overlaps an inline-code span — same drop in Rust
            if t and "\0" not in t and target_clear(m):
                yield i, "wiki", t
        for m in MDLINK_RE.finditer(scan):
            if "\0" not in m.group(2) and target_clear(m):
                yield i, "md", m.group(2)

# --------------------------------------------------------------------------
# Persistent incremental index (un-parked 2026-08-27; measured 2026-08-26/27:
# graph/frontmatter commands re-read the whole corpus per invocation, 180-250 ms
# of which ~72% is per-file open() syscalls — see bench/index_bench.py).
#
# DESIGN (three-model panel + independent Codex review, 2026-08-27):
#   - Derived, DISPOSABLE artifact: any doubt -> delete and rebuild (~sub-second).
#     Never repaired, never served partially. Lives OUTSIDE the vault.
#   - Freshness: every invocation stat-walks the vault (no reads) and diffs
#     (mtime_ns, size, inode) per file against the DB by EQUALITY (never
#     "newer than": git checkouts and mtime rewinds defeat watermarks). Only
#     changed files are re-read. A just-edited note is fresh on the next command.
#   - The git "racily clean" rule: any file whose mtime_ns >= the index's own
#     last commit stamp is re-hashed (sha256) even when stat matches, closing
#     the same-tick same-size rewrite hole.
#   - Raw link targets are stored, never resolved destinations — bare-link
#     winners depend on the duplicate-basename population, so resolution
#     happens at query time against the CURRENT population (Codex review).
#   - Fail-closed = fall back to the live scan on ANY index doubt. The index is
#     an accelerator, not an authority; correctness never depends on it.
#   - PARSER_VERSION pins the lexer: bump it when link/frontmatter parsing
#     changes and every existing DB self-invalidates.
# Kill switch: VV_NO_INDEX=1 (also how the bench measures before/after).

PARSER_VERSION = 3   # v3: multi-line YAML block lists in fm_props
INDEX_ROOT = os.environ.get("VV_INDEX_ROOT") or os.path.expanduser("~/.cache/vv/index")


def _index_db_path():
    key = hashlib.sha256(_VAULT_REAL.encode()).hexdigest()[:16]
    return os.path.join(INDEX_ROOT, key + ".sqlite")


def _index_stat_walk(scope=None):
    """rel_path -> (mtime_ns, size, inode); no file reads. scope = vault-relative
    folder to confine the walk (freshness is only needed for files a scoped
    command will actually read)."""
    global _walked
    m = {}
    root = os.path.join(VAULT, scope) if scope else VAULT
    if not scope:
        # a full-vault sync walk is the freshest completeness evidence the
        # invocation has: record its errors and count it (an index
        # sync after resolve()'s walk could prune a newly unreadable note
        # while the probe reused the older, clean walk)
        _walk_errors.clear(); _walked += 1
    for dirpath, dirs, names in os.walk(root, onerror=_walk_onerror if not scope else None):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        for n in names:
            if n.endswith(".md"):
                fp = os.path.join(dirpath, n)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if not os.access(fp, os.R_OK):
                    # the index-backed link scan never opens notes: an unreadable
                    # note must still count as incomplete evidence
                    r_ = os.path.relpath(fp, VAULT)
                    if r_ not in _walk_errors:
                        _walk_errors.append(r_)
                m[os.path.relpath(fp, VAULT)] = (st.st_mtime_ns, st.st_size, st.st_ino)
    return m


def _index_parse(fp):
    """One read -> (sha256, props_json, link_rows). The Python lexer is the
    semantic authority (engine-parity tests hold Rust to it), so rows cached
    here are exactly what scan_links would have yielded."""
    raw = open(fp, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()
    # universal-newline translation, matching text-mode open(): the live lexer
    # sees \n-only text, so cached rows must be lexed from the same bytes
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    fm, _ = split_fm(text)
    props = fm_props(fm)
    links = [(i, kind, tgt) for i, kind, tgt in link_targets_in(text)]
    pipes = _table_pipe_findings(text)
    return sha, json.dumps(props), links, pipes


class _Index:
    def __init__(self, con):
        self.con = con

    def rel_paths(self):
        return [r[0] for r in self.con.execute("SELECT path FROM files ORDER BY path")]

    def props(self):
        for path, pj in self.con.execute("SELECT path, props FROM files ORDER BY path"):
            yield path, json.loads(pj)

    def links_for(self, rel_path):
        for line, kind, tgt in self.con.execute(
                "SELECT l.line, l.kind, l.target FROM links l JOIN files f ON f.id = l.file_id "
                "WHERE f.path = ? ORDER BY l.line", (rel_path,)):
            yield os.path.join(VAULT, rel_path), line, kind, tgt

    def links(self, needle=None):
        q = "SELECT f.path, l.line, l.kind, l.target FROM links l JOIN files f ON f.id = l.file_id"
        rows = self.con.execute(q + " ORDER BY f.path, l.line")
        n = needle.lower() if needle else None
        for path, line, kind, tgt in rows:
            if n and kind == "wiki" and n not in tgt.lower():
                continue
            yield os.path.join(VAULT, path), line, kind, tgt


_IDX = None          # resolved once per process: _Index, or False after a fallback
_IDX_STAMP_SLOP_NS = 2_000_000_000   # racily-clean window: 2 s


def index_handle(sync=True, scope=None):
    """The index for this vault, freshly synced — or None (caller uses the live
    scan). Never raises; never serves without a completed sync. scope confines
    the freshness walk to one folder — ONLY for commands that read nothing
    outside it (board/props with a folder); link queries always sync fully."""
    global _IDX
    if _IDX is not None:
        return _IDX or None
    if os.environ.get("VV_NO_INDEX") or (
            os.environ.get("VV_JOURNAL_ROOT") and not os.environ.get("VV_INDEX_ROOT")):
        # test mode (VV_JOURNAL_ROOT) without an explicit index root: stay on
        # live scans so throwaway fixture vaults never litter ~/.cache/vv/index
        _IDX = False
        return None
    try:
        h = _index_sync(scope)
        if scope is not None:
            return h            # scoped handles are not cached process-wide
        _IDX = h
    except Exception:
        try:                       # corrupt/unreadable DB: quarantine, next run rebuilds
            os.rename(_index_db_path(), _index_db_path() + ".bad")
        except OSError:
            pass
        _IDX = False
    return _IDX or None


def _index_sync(scope=None):
    import sqlite3
    os.makedirs(INDEX_ROOT, exist_ok=True)
    con = sqlite3.connect(_index_db_path(), timeout=5)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")   # OFF by default: CASCADE is inert without it
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA mmap_size=67108864")   # map the DB (~2 MB) into memory:
    # page lookups become pointer derefs into the kernel page cache instead of
    # read() syscalls (panel recommendation 2026-08-27)
    con.execute("PRAGMA temp_store=MEMORY")
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver != PARSER_VERSION:
        con.executescript("DROP TABLE IF EXISTS pipes; DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS files; "
                          "DROP TABLE IF EXISTS meta;")
        con.executescript("""
            CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT UNIQUE,
                mtime_ns INTEGER, size INTEGER, ino INTEGER, sha TEXT, props TEXT);
            CREATE TABLE links(file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
                line INTEGER, kind TEXT, target TEXT);
            CREATE INDEX links_file ON links(file_id);
            CREATE TABLE pipes(file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
                line INTEGER, target TEXT);
            CREATE INDEX pipes_file ON pipes(file_id);
            CREATE TABLE meta(k TEXT PRIMARY KEY, v INTEGER);
        """)
        con.execute(f"PRAGMA user_version={PARSER_VERSION}")
        con.commit()
    stamp = {k: v for k, v in con.execute("SELECT k, v FROM meta")}.get("commit_ns", 0)
    disk = _index_stat_walk(scope)
    if scope:
        q = con.execute("SELECT id, path, mtime_ns, size, ino, sha FROM files "
                        "WHERE path = ? OR path LIKE ?", (scope, scope + os.sep + "%"))
    else:
        q = con.execute("SELECT id, path, mtime_ns, size, ino, sha FROM files")
    db = {p: (m, s, i, sha, fid) for fid, p, m, s, i, sha in q}
    now_ns = time.time_ns()
    changed, gone = [], []
    for p, st in disk.items():
        row = db.get(p)
        if row is None or row[:3] != st:
            changed.append(p)
        elif st[0] >= stamp - _IDX_STAMP_SLOP_NS:
            # racily clean: stat matches but the write may share the commit tick
            try:
                if hashlib.sha256(open(os.path.join(VAULT, p), "rb").read()).hexdigest() != row[3]:
                    changed.append(p)
            except OSError:
                changed.append(p)
    gone = [p for p in db if p not in disk]
    if changed or gone:
        with con:                                   # one transaction
            def _drop(path):
                for tbl in ("links", "pipes"):
                    con.execute(f"DELETE FROM {tbl} WHERE file_id IN "
                                "(SELECT id FROM files WHERE path=?)", (path,))
                con.execute("DELETE FROM files WHERE path=?", (path,))
            for p in gone:
                _drop(p)
            for p in changed:
                fp = os.path.join(VAULT, p)
                try:
                    sha, pj, links, pipes = _index_parse(fp)
                    st = os.stat(fp)
                except OSError:
                    _drop(p)
                    continue
                if (st.st_mtime_ns, st.st_size, st.st_ino) != disk[p]:
                    raise RuntimeError("torn read during sync")   # -> fallback
                _drop(p)
                cur = con.execute(
                    "INSERT INTO files(path, mtime_ns, size, ino, sha, props) VALUES(?,?,?,?,?,?)",
                    (p, st.st_mtime_ns, st.st_size, st.st_ino, sha, pj))
                fid = cur.lastrowid
                con.executemany("INSERT INTO links VALUES(?,?,?,?)",
                                [(fid, i, k, tg) for i, k, tg in links])
                con.executemany("INSERT INTO pipes VALUES(?,?,?)",
                                [(fid, i, tg) for i, tg in pipes])
            if scope is None:   # scoped syncs never advance the racy stamp:
                # unscoped files were not revisited, so their racy window must
                # stay open until a FULL sync re-hashes them
                con.execute("INSERT OR REPLACE INTO meta VALUES('commit_ns',?)", (now_ns,))
    return _Index(con)


def cmd_index(*args):
    if "--rebuild" in args:
        for suf in ("", "-wal", "-shm", ".bad"):
            try:
                os.remove(_index_db_path() + suf)
            except OSError:
                pass
        h = index_handle()
        if h is None:
            die("engine: index rebuild failed — commands fall back to live scans")
        out(f"rebuilt: {len(h.rel_paths())} notes indexed at {_index_db_path()}")
        return
    h = index_handle()
    if h is None:
        out("index: DISABLED or unavailable (live scans in use)")
        return
    n = len(h.rel_paths())
    nl = h.con.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    sz = os.path.getsize(_index_db_path())
    out(f"index: {n} notes, {nl} links, {sz//1024} KB, parser v{PARSER_VERSION}")
    out(f"path: {_index_db_path()}")


def basename_index():
    """lowercased basename -> [paths]. The link graph's completeness is probed
    here — the one entry every link-scan consumer (backlinks, impact, orphans,
    unresolved, lint, and the rename/move/trash rewrite) goes through — so an
    unreadable directory warns a read and refuses a write (see _incomplete)
    instead of under-reporting silently over an index that prunes what the
    walk could not see."""
    idx = {}
    h = index_handle()
    if h is not None:
        if not _walked:
            list(md_files())         # the index does not walk; a probe walk does (once per invocation)
        paths = (os.path.join(VAULT, r) for r in h.rel_paths())
    else:
        paths = list(md_files())
    if _walk_errors:
        _incomplete("the link graph is complete")
    for p in paths:
        idx.setdefault(os.path.basename(p)[:-3].lower(), []).append(p)
    return idx

def occurrences(source_fp, include_bare=True):
    """Files with rewritable link occurrences of source. Returns (hits, ambiguous_note).
    hits = {path: n_occurrences}. Bare-name links count only if source basename is unique."""
    src_base = os.path.basename(source_fp)[:-3].lower()
    src_rel_noext = rel(source_fp)[:-3].lower()
    idx = basename_index()
    ambiguous = len(idx.get(src_base, [])) > 1
    hits = {}
    for p, _i, kind, tgt in scan_links(needle=src_base):
        t = tgt.strip().lower()
        if kind == "wiki":
            t_noext = t[:-3] if t.endswith(".md") else t  # [[Note.md]] is the same target as [[Note]]
            if t_noext == src_base:   # bare form — winner rules, even for root notes
                if include_bare and bare_resolves(p, source_fp, idx):
                    hits[p] = hits.get(p, 0) + 1
            elif t_noext == src_rel_noext:
                hits[p] = hits.get(p, 0) + 1
        elif link_matches(p, kind, tgt, source_fp, src_base, src_rel_noext, idx):
            hits[p] = hits.get(p, 0) + 1
    return hits, ambiguous

def cmd_show(ref, *args):
    max_bytes, start = 4000, "H0"
    it = iter(args)
    for a in it:
        if a == "--max-bytes": max_bytes = int(next(it))
        elif a == "--from": start = next(it)
    lines, secs = parse(read_raw(resolve(ref)))
    started = False
    used = 0
    for s in secs:
        if s["id"] == start:
            started = True
        if not started:
            continue
        t = sec_text(lines, s)
        # BYTES, not characters: `show` exists to bound context cost, and len()
        # on a non-ASCII section under-counts by up to 4x. Measured 2026-08-26:
        # --max-bytes 1000 emitted 20,009 bytes. Same chars-vs-bytes class as the
        # metrics fix earlier that day -- the metric was corrected, the ENFORCER
        # was not.
        tb = len(t.encode("utf-8"))
        if tb == 0:
            continue          # an empty preamble section still cost a newline
        # `used` counts EMITTED bytes, newline included: out() adds one per call,
        # and leaving it out put the total over the cap by exactly that much.
        if used + tb + 1 > max_bytes:
            if used > 0:
                more = (f"[more: {s['id']} '{s['title']}' {tb}B "
                        f"— continue: vv show {ref} --from {s['id']}]")
                if used + len(more.encode("utf-8")) + 1 > max_bytes:
                    more = "[more]"
                # If even "[more]" does not fit, it is still emitted: a budget
                # under ~32B cannot carry a continuation marker, and overshooting
                # by a few bytes there is strictly better than truncating
                # SILENTLY, which would look like the note simply ended.
                out(more)
                break
            # A single oversized section used to bypass the cap entirely (the
            # guard required used > 0), so the advertised ceiling was not a
            # ceiling. Truncate on a UTF-8 boundary instead: the cap holds AND
            # the caller still makes progress, which returning nothing would not.
            marker = (f"[truncated: {s['id']} '{s['title']}' is {tb}B of a {max_bytes}B "
                      f"budget — read it whole with: vv read {ref} {s['id']}]")
            # The marker and the newlines out() adds count against the budget
            # too, or the ceiling is still exceeded -- by less, which is the
            # same bug. Two out() calls => two newlines.
            room = max_bytes - used - len(marker.encode("utf-8")) - 2
            if room <= 0:
                marker = "[truncated]"
                room = max_bytes - used - len(marker.encode("utf-8")) - 2
            if room > 0:
                # sec_text already ends with a newline and out() adds one, so the
                # slice is rstripped -- otherwise the total lands 1 byte over.
                out(t.encode("utf-8")[:room].decode("utf-8", errors="ignore").rstrip("\n"))
            out(marker)
            used = max_bytes
            break
        out(t)
        used += tb + 1
    if not started:
        die(f"not-found: no section {start}", nxt=f"vv outline {_q(ref)}")

def cmd_deadends():
    entries = []
    h = index_handle()
    if h is not None:
        if not _walked:
            list(md_files())         # completeness probe: this read never touches basename_index()
        linked = {r[0] for r in h.con.execute(
            "SELECT DISTINCT f.path FROM links l JOIN files f ON f.id = l.file_id")}
        entries = [{"path": rp} for rp in h.rel_paths() if rp not in linked]
    else:
        for p in sorted(rel(p) for p in md_files()):
            _t = _read_lossy(os.path.join(VAULT, p))
            if _t is None:
                continue
            if not any(True for _ in link_targets_in(_t)):
                entries.append({"path": p})
    if _walk_errors:
        _incomplete("the link graph is complete")
    _list_out(entries, len(entries), "deadends", cmd="deadends")

def cmd_changed(*args):
    """Paths changed since a timestamp — the cheap "what moved" answer that
    replaces whole-vault rescans in agent loops. Strictly newer than --since;
    mtime desc then path, so the freshest note is always line one."""
    since = None
    al = list(args)
    if "--since" in al and al.index("--since") + 1 < len(al):
        raw = al[al.index("--since") + 1]
        if raw.isdigit():
            since = float(raw)
        else:
            import datetime
            try:
                since = datetime.datetime.fromisoformat(raw).timestamp()
            except ValueError:
                die(f"usage: --since {raw} is neither epoch seconds nor ISO", nxt="vv changed --since 2026-08-27")
    if since is None:
        die("usage: changed requires --since <epoch|ISO>", nxt="vv changed --since 2026-08-27")
    hits = []
    for p_ in md_files():
        try:
            mt = os.stat(p_).st_mtime
        except OSError:
            continue
        if mt > since:
            hits.append((mt, rel(p_)))
    hits.sort(key=lambda x: (-x[0], x[1]))
    import datetime
    rows = [{"path": rp, "mtime": datetime.datetime.fromtimestamp(mt).isoformat(timespec="seconds")}
            for mt, rp in hits]
    _list_out(rows, len(rows), "changed", cmd="changed")

def cmd_trash(ref, *args):
    """Journaled removal. Rewrites NOTHING — rewriting would repoint links into
    .trash/ — so the dry-run reports the files whose links will BREAK, and the
    plan digest binds --apply to exactly that reviewed blast radius. The note
    lands in .trash/ (a dot-dir: invisible to every scan, so it leaves the
    graph the moment it moves). A duplicate-basename source is refused for the
    same reason move refuses it: removing one silently repoints the survivors'
    bare links. Recovery: the same journal endpoints as rename/move — a crash
    between the move and the commit is reversed by doctor --rollback."""
    apply_, expect = _relocate_tail("trash", (ref,), args)   # before resolve: syntax outranks lookup
    fp = resolve(ref)
    src_rel = rel(fp)
    hits, ambiguous = occurrences(fp, include_bare=True)
    if ambiguous:
        die("refused: source basename is ambiguous in vault", nxt="resolve duplicate notes first")
    base = os.path.basename(src_rel)
    dest_rel = os.path.join(".trash", base)
    n = 2
    while os.path.exists(os.path.join(VAULT, dest_rel)):
        dest_rel = os.path.join(".trash", f"{base[:-3]}-{n}.md")
        n += 1
    canon = ["trash", src_rel, dest_rel, "src:" + _file_sha256(fp)]
    for p_ in sorted(hits, key=rel):
        with open(p_, "rb") as f:
            canon.append(f"{rel(p_)}:{hits[p_]}:{hashlib.sha256(f.read()).hexdigest()}")
    plan_id = sha8("\n".join(canon))
    out(f"plan {plan_id}: trash {src_rel} -> {dest_rel}")
    out(f"files with links that will BREAK: {len(hits)} ({sum(hits.values())} occurrences)")
    for p_, n_ in sorted(hits.items()):
        out(f"  {n_}\t{rel(p_)}")
    if not apply_:
        out(f"(dry-run — apply with: --apply {plan_id} to bind to THIS plan)")
        return
    if expect and expect != plan_id:
        die(f"stale: plan is now {plan_id}, you reviewed {expect}", 3, nxt="re-run the dry-run")
    _dirty_gate()
    jdir = _journal_start("trash", [fp], src=src_rel, dest=dest_rel)
    try:
        os.makedirs(os.path.join(VAULT, ".trash"), exist_ok=True)
        _journal_phase(jdir, "renaming")
        os.rename(fp, os.path.join(VAULT, dest_rel))
        _journal_phase(jdir, "renamed")
        if os.environ.get("VV_FAULT_KILL_AFTER_RENAME"):
            os._exit(137)  # same hard-kill injector as relocate: bypasses handlers entirely
        _journal_done(jdir)
    except BaseException:
        _journal_rollback(jdir)
        raise
    out(f"trashed {src_rel} -> {dest_rel} ({len(hits)} file(s) now hold broken links)")

def cmd_unresolved():
    """Wiki links whose target resolves to no note. Resolution mirrors what the
    graph commands actually do (link_matches): bare targets check the basename
    index and path-qualified targets (containing '/') check exact vault-relative
    paths — plus Templates/ (lint's rule: a link to a template is a real target).
    Markdown links are out of scope (rename doesn't rewrite them either;
    documented limit)."""
    idx = basename_index()
    stems = set(idx.keys())
    relset = {rel(p_).lower()[:-3] for ps in idx.values() for p_ in ps}
    import glob
    for p_ in glob.glob(os.path.join(VAULT, "Templates/**/*.md"), recursive=True):
        stems.add(os.path.basename(p_)[:-3].lower())
        relset.add(rel(p_).lower()[:-3])
    rows = []
    for p_, i, kind, tgt in scan_links():
        if kind != "wiki":
            continue
        tl = tgt.strip().lower()
        tl = tl[:-3] if tl.endswith(".md") else tl
        if (tl in relset) if "/" in tl else (tl in stems):
            continue
        rows.append({"from": rel(p_), "line": i + 1, "target": tgt})
    rows.sort(key=lambda r: (r["from"], r["line"]))
    _list_out(rows, len(rows), "unresolved", cmd="unresolved",
              fmt=lambda r: f"{r['from']}\t{r['line']}\t{r['target']}")

def cmd_templates():
    import glob
    from collections import Counter
    troot = os.path.join(VAULT, "Templates")
    paths = sorted(glob.glob(os.path.join(glob.escape(troot), "**", "*.md"), recursive=True))
    stems = [os.path.basename(p_)[:-3] for p_ in paths]
    dup = {s for s, n in Counter(stems).items() if n > 1}
    # a stem present in more than one subfolder is marked with its location —
    # `new --template` refuses these, and the listing must say why
    rows = [({"name": s, "ambiguous": True,
              "path": os.path.relpath(p_, troot)[:-3]} if s in dup
             else {"name": s})
            for s, p_ in zip(stems, paths)]
    rows.sort(key=lambda r: (r["name"], r.get("path", "")))
    _list_out(rows, len(rows), "templates", cmd="templates",
              fmt=lambda r: f"{r['name']}\t(ambiguous: {r['path']})" if "ambiguous" in r else r["name"])

def cmd_prepend(ref, text):
    """Insert TEXT after the frontmatter (Obsidian-CLI semantics) — or at the
    very top when there is none; an unterminated fm block is body and stays
    untouched below the insertion. CAS-guarded like append; BOM, CRLF and
    EOF-newline preserved byte-for-byte."""
    _dirty_gate()
    fp = resolve(ref)
    _sig = file_sig(fp)
    cur = read_raw(fp)
    fm, body, tail, bom = split_fm_full(cur)
    if fm is None:
        first = cur[len(bom):].split("\n", 1)[0]
        eol = "\r\n" if first.endswith("\r") and "\n" in cur[len(bom):] else "\n"
        ins = text.replace("\r\n", "\n").replace("\n", eol) + eol
        new = bom + ins + cur[len(bom):]
    else:
        eol = tail if tail in ("\n", "\r\n") else _last_eol(cur)   # the closing --- line's own terminator
        ins = text.replace("\r\n", "\n").replace("\n", eol) + eol
        head_len = len(cur) - len(body)
        new = cur[:head_len] + ("" if tail else eol) + ins + body
    atomic_write(fp, new, expect_sig=_sig)
    out(f"prepended to {rel(fp)}")

# Read/query commands batch may run — writers stay one-invocation-one-op so
# every write keeps its own CAS/exit-code surface.
_BATCH_READS = {"outline", "read", "head", "resolve", "search", "show",
                "backlinks", "links", "impact", "orphans", "deadends",
                "board", "tags", "props", "changed", "unresolved", "templates"}

def cmd_batch():
    """JSONL ops on stdin, one process, one result record per op — startup and
    the vault stat-walk are paid once instead of N times. Output is always
    JSONL regardless of --jsonl; a bad op yields its own error record and the
    batch continues (exit 0 = the batch ran; per-op exits live in the records)."""
    import io, contextlib
    if sys.stdin.isatty():
        # No piped ops: refuse instead of blocking silently at the terminal.
        die('usage: batch reads JSONL ops from stdin', nxt='printf \'{"cmd":"tags","args":[]}\\n\' | vv batch')
    for i, line in enumerate(sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            op = json.loads(line)
            # JSON strings may carry \u0000 — the one byte argv and filenames
            # cannot — and NUL is die()'s suggestion-line sentinel; escape it
            # here so a batch op can never forge a second stderr line
            cmd, cargs = op["cmd"], [str(x).replace("\x00", "\\x00") for x in op.get("args", [])]
            if cmd not in _BATCH_READS:
                raise ValueError(f"'{cmd}' is not a batch-able read command")
            fn = CMDS[cmd]
        except Exception as e:
            print(json.dumps({"i": i, "exit": 1, "error": f"bad-op: {e}"}, ensure_ascii=False))
            continue
        o, e_ = io.StringIO(), io.StringIO()
        code = 0
        try:
            with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e_):
                _check_arity(cmd, fn, cargs)
                fn(*cargs)
        except SystemExit as ex:
            code = ex.code if isinstance(ex.code, int) else 1
        except Exception as ex:
            code = 1
            e_.write(f"internal: {ex!r}")
        rec = {"i": i, "exit": code}
        if code == 0:
            rec["out"] = o.getvalue().rstrip("\n")
        else:
            rec["error"] = (e_.getvalue() or o.getvalue()).rstrip("\n")
        print(json.dumps(rec, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8"), flush=True)

def _git(args_):
    import subprocess
    return subprocess.run(["git", "-C", VAULT] + args_, capture_output=True, text=True).stdout.strip()

def cmd_impact(ref, *args):
    fp = resolve(ref)
    hits, ambiguous = occurrences(fp)
    out(f"note: {rel(fp)}")
    if ambiguous:
        out("AMBIGUOUS: basename shared with another note — bare-name links NOT counted or rewritable")
    out(f"incoming-link files: {len(hits)} ({sum(hits.values())} occurrences)")
    for p, n in sorted(hits.items(), key=lambda kv: -kv[1])[:15]:
        out(f"  {n}\t{rel(p)}")
    dirty = _git(["status", "--porcelain", "--", rel(fp)])
    out(f"git: {'DIRTY — uncommitted changes' if dirty else 'clean'}")
    fm, _ = split_fm(read_raw(fp))
    props = fm_props(fm)
    out(f"frontmatter: type={props.get('type','-')} status={props.get('status','-')}")

def _vault_journal_root():
    """Journals are scoped per vault (sqlx keeps its migration bookkeeping inside
    the database it describes — same idea): a leftover journal for another vault
    must neither block this one nor ever be rolled back into it."""
    vid = hashlib.sha256(_VAULT_REAL.encode()).hexdigest()[:12]
    return os.path.join(JOURNAL_ROOT, vid)

def _pending_journals():
    root = _vault_journal_root()
    import glob
    return sorted(glob.glob(os.path.join(glob.escape(root), "*"))) if os.path.isdir(root) else []

def _dirty_gate():
    """A pending journal means an earlier apply did not finish — no write command
    runs until it is resolved (sqlx's Dirty-version gate, adapted). Exit 4 matches
    doctor's unresolved-journal code."""
    js = _pending_journals()
    if js:
        die(f"dirty: pending journal {os.path.basename(js[0])} — resolve with vv doctor "
            f"(rollback or discard) before writing", 4)

def _journal_write_manifest(jdir, manifest):
    """Replace the manifest atomically: a torn manifest is an unrecoverable
    journal, which is strictly worse than the crash it exists to survive."""
    tmp = os.path.join(jdir, "manifest.json.tmp")
    with open(tmp, "w") as f:
        json.dump(manifest, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(jdir, "manifest.json"))


def _journal_phase(jdir, phase, **fields):
    """Persist transaction PHASE (and any endpoints) before the step it describes.

    Everything but the file backups used to live in process memory, so a hard
    crash left recovery blind: it could not know a rename had happened, nor what
    THIS process had written. See _journal_rollback for what that cost.
    """
    mpath = os.path.join(jdir, "manifest.json")
    try:
        man = json.load(open(mpath))
    except (OSError, ValueError):
        return
    man["phase"] = phase
    man.update(fields)
    _journal_write_manifest(jdir, man)


def _journal_written(jdir, rel_path, sha):
    """Append what we just wrote, so recovery after a crash can CLASSIFY.

    Append-only and flushed per line: a partial last line is discarded on read,
    which is the correct failure mode -- an unrecorded write is treated as
    someone else's bytes and left alone rather than clobbered.
    """
    try:
        with open(os.path.join(jdir, "written.jsonl"), "a") as f:
            f.write(json.dumps({"rel": rel_path, "sha256": sha}) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass


def _journal_written_map(jdir):
    out_ = {}
    try:
        for line in open(os.path.join(jdir, "written.jsonl")):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue          # torn final line from a crash mid-append
            out_[rec["rel"]] = rec["sha256"]
    except OSError:
        return None               # no record at all -> caller decides
    return out_


def _journal_start(name, files, src=None, dest=None):
    import datetime
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    jdir = os.path.join(_vault_journal_root(), f"{ts}-{name}")
    os.makedirs(jdir)
    manifest = {"op": name, "ts": ts, "vault": _VAULT_REAL, "files": {}, "sha256": {},
                "phase": "prepare", "src": src, "dest": dest}
    import shutil as _sh
    for idx, fp in enumerate(files):  # index key — collision-proof (rel-path %2F encoding was not)
        key = f"f{idx}.bak"
        _sh.copy2(fp, os.path.join(jdir, key))
        manifest["files"][rel(fp)] = key
        with open(fp, "rb") as f:
            manifest["sha256"][rel(fp)] = hashlib.sha256(f.read()).hexdigest()
    _journal_write_manifest(jdir, manifest)
    return jdir

def _journal_rollback(jdir, written=None):
    """Restore journaled files — but CLASSIFY each first (adapted from sqlx's
    checksum checks): bytes that are neither the journaled original nor our own
    write belong to another writer and are left alone, never clobbered.
    `written` maps rel-path -> sha256 of what THIS process wrote (None = restore
    unconditionally, the pre-classification behavior). Returns rel-paths left."""
    mpath = os.path.join(jdir, "manifest.json")
    if not os.path.exists(mpath):
        # Killed during _journal_start, before the first manifest existed. There
        # is nothing to restore and nothing was written yet; refuse loudly rather
        # than raising a traceback out of doctor.
        die(f"conflict: journal {os.path.basename(jdir)} has no manifest (killed during "
            f"preparation)", 1, nxt="vv doctor --discard")
    man = json.load(open(mpath))
    import shutil as _sh
    left = []

    # A hard crash between os.rename() and _journal_done left the note at BOTH
    # ends: recovery restored the backup at the source path but knew nothing of
    # the destination, then deleted the journal and exited successfully. The
    # endpoints are now durable, so reverse the move FIRST -- before restoring
    # any backup -- exactly as the in-process handler does.
    src_r, dest_r = man.get("src"), man.get("dest")
    if src_r and dest_r:
        src_p, dest_p = os.path.join(VAULT, src_r), os.path.join(VAULT, dest_r)
        if os.path.exists(dest_p) and not os.path.exists(src_p):
            try:
                os.rename(dest_p, src_p)
            except OSError:
                left.append(dest_r)

    # After a crash the caller has no in-memory `written` map, and passing None
    # meant "restore unconditionally" -- which would clobber an edit Obsidian
    # made AFTER the crash. The per-write record on disk restores classification.
    if written is None:
        written = _journal_written_map(jdir)
    for r_, key in man["files"].items():
        live_p = os.path.join(VAULT, r_)
        try:
            with open(live_p, "rb") as f:
                live_h = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            live_h = None
        if live_h is not None and live_h == man.get("sha256", {}).get(r_):
            continue   # untouched since journaling — nothing to undo
        if written is not None:
            if r_ not in written:
                # We never wrote it; the change is someone else's — leave it.
                #
                # A review proposed reporting this as a conflict, on the grounds
                # that a changed-but-unrecorded file might be OUR partial write
                # whose log entry never landed. Write-ahead logging closes that
                # window directly -- the intended hash is now recorded BEFORE the
                # file is touched -- so this branch can only mean a third party,
                # and a journaled-but-never-written file being edited externally
                # is normal, not a conflict. Pinned by V12c/V12d.
                continue
            if live_h is not None and live_h != written[r_]:
                left.append(r_)   # our write was overwritten since — do not clobber
                continue
        _sh.copy2(os.path.join(jdir, key), live_p)
    return left

def _journal_done(jdir):
    import shutil as _sh
    _sh.rmtree(jdir)

def _rewrite_links(text, source_fp, new_rel_noext, rename_base, linking_fp=None):
    """Rewrite active links to source. new_rel_noext = new vault-relative path w/o .md;
    rename_base = new bare name (None if unchanged). linking_fp = the file being rewritten
    (so relative md-links can be rewritten relatively, matching how occurrences() counts them)."""
    src_base = os.path.basename(source_fp)[:-3]
    src_rel_noext = rel(source_fp)[:-3]
    new_fp_abs = os.path.join(VAULT, new_rel_noext + ".md")
    lines, fenced, cmask = masked_lines(text)
    changed = 0
    for i, l in enumerate(lines):
        if i in fenced:
            continue
        # a link the scanner doesn't count must not be rewritten either:
        # inline code spans + HTML-comment spans (same masking as link_targets_in),
        # judged by link start AND target span — an overlap that only touches the
        # alias leaves the link real, same as the scanner
        spans = code_spans(l) + cmask.get(i, [])
        def in_span(pos):
            return any(a <= pos < b for a, b in spans)
        def blocked(m):
            a2, b2 = m.start(2), m.end(2)
            return in_span(m.start()) or any(a < b2 and a2 < b for a, b in spans)
        def wiki_repl(m):
            tgt, esc = wiki_target(m)
            pipe_esc = "\\" if esc else ""   # keep [[Note\|alias]] escaped after rewrite
            t = tgt.lower()
            ext = ".md" if t.endswith(".md") else ""   # preserve the author's [[Note.md]] style
            t_noext = t[:-3] if ext else t
            if t_noext == src_base.lower():   # bare form — never treated as a path form
                if rename_base:
                    return m.group(1) + rename_base + ext + pipe_esc + m.group(3) + m.group(4)
                return None   # move keeps bare links: they still resolve by name
            if t_noext == src_rel_noext.lower():
                return m.group(1) + new_rel_noext + ext + pipe_esc + m.group(3) + m.group(4)
            return None
        def md_repl(m):
            import urllib.parse
            dec = urllib.parse.unquote(m.group(2))
            is_relative = not os.path.isabs(dec) and (dec.startswith("./") or dec.startswith("../")
                          or (linking_fp and os.path.normpath(os.path.join(os.path.dirname(linking_fp), dec)) == source_fp
                              and os.path.normpath(os.path.join(VAULT, dec)) != source_fp))
            matches_root = os.path.normpath(os.path.join(VAULT, dec)) == source_fp
            matches_rel = linking_fp and os.path.normpath(os.path.join(os.path.dirname(linking_fp), dec)) == source_fp
            if matches_rel and is_relative and linking_fp:
                newrel = os.path.relpath(new_fp_abs, os.path.dirname(linking_fp))
                return m.group(1) + urllib.parse.quote(newrel) + m.group(3)
            if matches_root:
                return m.group(1) + urllib.parse.quote(new_rel_noext + ".md") + m.group(3)
            return None
        # ONE position-stable pass: all matches and spans are located on the ORIGINAL
        # line, then replacements apply right-to-left so earlier offsets never go
        # stale (sequential re.sub passes consulted dead coordinates — review
        # 2026-08-26, mixed active/inert lines made valid renames abort).
        repls = []
        for regex, repl in ((LINK_RE, wiki_repl), (MDLINK_RE, md_repl)):
            for m in regex.finditer(l):
                if blocked(m):
                    continue
                r = repl(m)
                if r is not None:
                    repls.append((m.start(), m.end(), r))
        for a, b, r in sorted(repls, reverse=True):
            l = l[:a] + r + l[b:]
        changed += len(repls)
        lines[i] = l
    return "\n".join(lines), changed

_RELOCATE = {"move", "rename", "trash"}   # commands whose *args tail is flags-only

def _file_sha256(fp):
    try:
        with open(fp, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError as e:
        # a plan cannot be bound to bytes that cannot be read
        die(f"unreadable: {rel(fp)} ({e.strerror})", nxt="fix the note's permissions, then re-run")

def _relocate_tail(cmd, operands, tail):
    """The trailing-argument GRAMMAR of rename/move/trash: after the fixed
    operands, the only accepted tokens are `--apply`, optionally followed by
    ONE 8-hex plan id (case-insensitive, normalised to lowercase). Anything
    else is a usage error, raised BEFORE the note resolves or a plan prints.

    Why a grammar and not `"--apply" in args`: `*args` swallowed extra
    positionals silently, so `vv move A B C D Dest --apply` used note B as the
    destination (four stray folders at the vault root once, exit 0), and
    a non-hex token after --apply degraded to an UNBOUND apply — the typo'd
    plan id was ignored and the write went ahead. A FLAG token in an operand
    slot (`vv move A --apply`, `vv move --apply A Dest`) is refused for the
    same reason: it would resolve `--apply` as a note or plan a move into a
    folder named `--apply` -- flag token meaning `-`-led with no whitespace in
    it, so a dash-led name carrying a space is an operand, not a refusal.
    Returns (apply, plan_id_or_None)."""
    names = _table_operands(cmd)
    synopsis = f"{cmd} takes {' '.join(names)}"
    template = _next_from_table(cmd, [])            # placeholders: the operands are suspect
    for nm, val in zip(names, operands):
        if _is_flag(val):
            die(f"usage: {synopsis}, got flag '{val}' where {nm} was expected (a name starting with '-' is spelled ./{val})",
                nxt=template)
    dry = _next_from_table(cmd, list(operands))     # the caller's dry-run, quoted
    apply_, token = False, None
    it = iter(tail)
    for tok in it:
        if tok == "--apply":
            if apply_:
                die(f"usage: --apply given twice", nxt=dry)
            apply_ = True
            tok2 = next(it, None)
            if tok2 is None:
                break
            if _is_flag(tok2):
                if tok2 == "--apply":
                    die(f"usage: --apply given twice", nxt=dry)
                die(f"usage: {synopsis} [--apply [SHA8]], got unknown flag '{tok2}'", nxt=dry)
            if not re.fullmatch(r"[0-9a-fA-F]{8}", tok2):
                die(f"usage: --apply takes an 8-hex plan id, got '{tok2}'", nxt=dry)
            token = tok2.lower()
        elif _is_flag(tok):
            die(f"usage: {synopsis} [--apply [SHA8]], got unknown flag '{tok}'", nxt=dry)
        else:
            hint = " (one note per call)" if cmd == "move" else ""
            die(f"usage: {synopsis}, got extra positional '{tok}'{hint}", nxt=template)
    return apply_, token

def _do_relocate(ref, dest_rel_noext, apply_, opname, expect_plan=None):
    fp = resolve(ref)
    src_rel = rel(fp)
    # the destination is a WRITE target and gets the same containment as every
    # other write path — an absolute dest or ../ escape must never leave the vault
    new_fp = contain(dest_rel_noext + ".md")
    dest_rel_noext = rel(new_fp)[:-3]
    if os.path.exists(new_fp):
        die(f"exists: target {dest_rel_noext}.md")
    new_base = os.path.basename(dest_rel_noext)
    rename_base = new_base if new_base.lower() != os.path.basename(fp)[:-3].lower() else None
    idx = basename_index()
    if rename_base and rename_base.lower() in idx:
        die(f"refused: another note already has basename '{new_base}' — bare links would be ambiguous")
    hits, ambiguous = occurrences(fp, include_bare=bool(rename_base))
    if ambiguous:
        # rename: bare links can't be rewritten safely. move: bare links aren't
        # rewritten at all, but relocating one duplicate CHANGES which note the
        # same-folder/shortest-path tiers resolve them to — silent repointing.
        die(f"refused: source basename is ambiguous in vault", nxt="resolve duplicate notes first")
    for p in sorted(hits, key=rel):
        # a backlink in a non-UTF-8 note was found by a lossy scan; rewriting
        # it would write replacement characters over the original bytes —
        # refused before any plan or journal exists, same code as read_raw
        try:
            _read_strict(p)
        except UnicodeDecodeError as e:
            die(f"utf8: {rel(p)} links to {src_rel} but is not valid UTF-8 ({e.reason} at byte {e.start}) — vv only edits UTF-8 notes", 5)
    # plan digest: operation + destination + every affected file's byte hash.
    # `--apply <digest>` then executes exactly the previewed blast radius or
    # exits stale — an edit or new link between preview and apply changes it.
    canon = [opname, src_rel, dest_rel_noext, "src:" + _file_sha256(fp)]
    for p in sorted(hits, key=rel):
        with open(p, "rb") as f:
            canon.append(f"{rel(p)}:{hits[p]}:{hashlib.sha256(f.read()).hexdigest()}")
    plan_id = sha8("\n".join(canon))
    out(f"plan {plan_id}: {opname} {src_rel} -> {dest_rel_noext}.md")
    out(f"files to rewrite: {len(hits)} ({sum(hits.values())} link occurrences)")
    for p, n in sorted(hits.items()):
        out(f"  {n}\t{rel(p)}")
    if not apply_:
        out(f"(dry-run — apply with: --apply, or --apply {plan_id} to bind to THIS plan)")
        return
    if expect_plan and expect_plan != plan_id:
        die(f"stale: plan is now {plan_id}, you reviewed {expect_plan}", 3, nxt="re-run the dry-run")
    # journal every file that will be written, plus the moved file itself (once)
    _dirty_gate()
    journal_targets = list(hits.keys()) + ([fp] if fp not in hits else [])
    # src/dest are recorded IN the journal so a hard crash mid-rename is
    # recoverable: without them, recovery cannot know the note moved.
    jdir = _journal_start(opname, journal_targets,
                          src=src_rel, dest=rel(new_fp))
    renamed = False
    written = {}   # rel-path -> sha256 of what WE wrote (rollback classifies with it)
    try:
        results = {}
        for p in hits:
            text = read_raw(p)
            new_text, changed = _rewrite_links(text, fp, dest_rel_noext, rename_base, linking_fp=p)
            if changed != hits[p]:
                raise RuntimeError(f"span mismatch in {rel(p)}: planned {hits[p]}, rewrote {changed}")
            results[p] = new_text
        fault_after = int(os.environ.get("VV_FAULT_AFTER", "-1"))
        # VV_FAULT_KIND=exit injects SystemExit instead — pins the BaseException
        # rollback path (a real read_raw exit-5 mid-apply takes it too)
        fault_exc = SystemExit if os.environ.get("VV_FAULT_KIND") == "exit" else RuntimeError
        for wi, (p, new_text) in enumerate(results.items()):
            if 0 <= fault_after <= wi:
                raise fault_exc(f"INJECTED FAULT after {wi} writes")
            # WRITE-AHEAD: record the INTENDED hash before touching the file.
            # The first version logged after the write, so a kill between
            # os.replace() and the log left a changed-but-unrecorded file --
            # which rollback then treated as another writer's bytes and skipped,
            # deleting the journal and reporting "originals restored" while vv's
            # own rewrite stayed on disk (Codex review 2026-08-26). Logging first
            # can only over-record, and an over-recorded file is one we compare
            # and correctly leave alone.
            _sha = hashlib.sha256(new_text.encode()).hexdigest()
            _journal_written(jdir, rel(p), _sha)
            atomic_write(p, new_text)
            written[rel(p)] = _sha
        if fault_after == len(results):
            raise RuntimeError(f"INJECTED FAULT after {len(results)} writes (pre-rename)")
        d = os.path.dirname(new_fp)
        if d:
            os.makedirs(d, exist_ok=True)
        # Phase is persisted BEFORE the rename, so a kill during it is still
        # recoverable: recovery reverses dest->src on the durable endpoints.
        _journal_phase(jdir, "renaming")
        os.rename(fp, new_fp)
        renamed = True
        _journal_phase(jdir, "renamed")
        if os.environ.get("VV_FAULT_KILL_AFTER_RENAME"):
            # Hard kill: os._exit bypasses `except BaseException`, finally blocks
            # and atexit, which is the whole point -- the existing injectors raise
            # catchable exceptions, so the in-process handler always tidied up and
            # the crash-recovery path was never exercised (review seat 2026-08-26).
            os._exit(137)
        # verification: read each file at its CURRENT location (source is now new_fp)
        old_base = os.path.basename(src_rel)[:-3].lower()
        old_rel_noext = src_rel[:-3].lower()
        stale = 0
        for p in results:
            cur_path = new_fp if p == fp else p
            for _, kind, tgt in link_targets_in(read_raw(cur_path)):
                t = tgt.strip().lower()
                t = t[:-3] if t.endswith(".md") else t
                if kind == "wiki" and (t == old_rel_noext or (rename_base and t == old_base)):
                    stale += 1
        if stale:
            raise RuntimeError(f"verification failed: {stale} stale links remain")
        _journal_done(jdir)
        out(f"applied: {len(results)} files rewritten, note {opname}d, verification clean")
    except BaseException as e:
        # BaseException, not Exception: read_raw exits via SystemExit on a non-UTF-8
        # file and Ctrl-C raises KeyboardInterrupt — both must roll back too.
        # Reverse the rename FIRST (if it happened) so journal-restore never leaves a duplicate.
        if renamed and os.path.exists(new_fp) and not os.path.exists(fp):
            os.rename(new_fp, fp)
        left = _journal_rollback(jdir, written)
        if left:
            die(f"conflict: ROLLED BACK ({e}); NOT restored (changed by another writer, journal kept "
                f"at {jdir}): {', '.join(left)}")
        _journal_done(jdir)   # clean rollback = nothing pending; don't trip the dirty gate
        die(f"rolled-back: ({e}); originals restored")

def cmd_rename(ref, new_name, *args):
    apply_, token = _relocate_tail("rename", (ref, new_name), args)   # before resolve: syntax outranks lookup
    fp = resolve(ref)
    dest = os.path.join(os.path.dirname(rel(fp)), new_name[:-3] if new_name.endswith(".md") else new_name)
    _do_relocate(ref, dest, apply_, "rename", token)

def cmd_move(ref, dest_folder, *args):
    apply_, token = _relocate_tail("move", (ref, dest_folder), args)
    fp = resolve(ref)
    dest = os.path.join(dest_folder.rstrip("/"), os.path.basename(rel(fp))[:-3])
    _do_relocate(ref, dest, apply_, "move", token)

def _table_pipe_findings(text):
    """[(line_idx0, raw_target)] for unescaped alias pipes inside wikilinks on
    table rows — Obsidian splits the cell at the pipe and renders NO link
    (oracle 2026-08-26). Shared by lint --quick (live path) and the index
    parser, so the two can never disagree."""
    res = []
    lines, fenced, cmask = masked_lines(text)
    fm_end = fm_bounds(lines)
    delim = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
    delim_rows = {i for i, l in enumerate(lines)
                  if i >= fm_end and i not in fenced and "|" in l and delim.match(l.rstrip("\r"))}
    table_rows = set()
    for d in delim_rows:
        j = d - 1
        if j >= 0 and "|" in lines[j]:
            table_rows.add(j)
        j = d + 1
        while j < len(lines) and "|" in lines[j] and j not in delim_rows:
            table_rows.add(j); j += 1
    for i, l in enumerate(lines):
        if i in fenced or i not in table_rows:
            continue
        for m in LINK_RE.finditer(strip_inline_code(l)):
            a2, b2 = m.start(2), m.end(2)
            if any(a < b2 and a2 < b for a, b in cmask.get(i, [])):
                continue
            if re.search(r"(?<!\\)\|", m.group(2) + m.group(3)):
                res.append((i, m.group(2).strip()))
    return res


def cmd_lint(*args):
    canonical = os.path.join(VAULT, ".claude/skills/vault-lint/vault_lint.py")
    if "--quick" not in args and os.path.exists(canonical):
        args = tuple(x for x in args if x != "--check")  # --check is --quick's; CI uses --quick
        import subprocess
        r = subprocess.run([sys.executable, canonical] + [a for a in args], cwd=VAULT)
        _log(_out_total, r.returncode); sys.exit(r.returncode)
    # --quick: native broken-wikilink scan (fence/inline-code aware, matching link_matches)
    # --limit is stripped globally in main() into _LIMIT (it collided with
    # this command's own flag parsing when the global strip landed — the flag
    # never reached us and the default silently reasserted itself; caught by
    # the real-vault gate, which has >50 findings where the fixture vault has
    # none). Same semantic, one owner.
    limit = _LIMIT if _LIMIT is not None else 50
    idx = basename_index()
    stems = set(idx.keys())
    relset = {rel(p).lower()[:-3] for ps in idx.values() for p in ps}
    import glob
    for p in sorted(glob.glob(os.path.join(VAULT, "Templates/**/*.md"), recursive=True)):
        stems.add(os.path.basename(p)[:-3].lower())
        relset.add(rel(p).lower()[:-3])
    findings = []
    h = index_handle()
    if h is not None:
        h_rels = h.rel_paths()
        stems2 = {os.path.basename(r)[:-3].lower() for r in h_rels} | stems
        relset2 = {r.lower()[:-3] for r in h_rels} | relset
        pipes = {}
        for path, line, tgt in h.con.execute(
                "SELECT f.path, p.line, p.target FROM pipes p JOIN files f ON f.id = p.file_id "
                "ORDER BY f.path, p.line"):
            pipes.setdefault(path, []).append((line, tgt))
        for rp in h_rels:
            for _fp, i, kind, tgt in h.links_for(rp):
                if kind != "wiki":
                    continue
                tl = tgt.strip().lower()
                if tl.startswith(("reference-", "feedback-", "project-", "user-")):
                    findings.append(("memory-slug", f"{rp}:{i+1}", tgt))
                    continue
                tl_noext = tl[:-3] if tl.endswith(".md") else tl
                resolved = (tl_noext in relset2) if "/" in tl_noext else (tl_noext in stems2)
                if not resolved:
                    findings.append(("broken-link", f"{rp}:{i+1}", tgt))
            for i, tgt in pipes.get(rp, []):
                findings.append(("table-pipe", f"{rp}:{i+1}", tgt))
        # an unreadable note met by the index sync was judged by the
        # basename_index() probe above (mutation M39: a second judge here is dead)
        _lint_report(findings, limit, check="--check" in args)
        return
    for p in sorted(md_files()):
        try:
            text = _read_strict(p)
        except UnicodeDecodeError:
            text = _read_lossy(p)   # linted as decoded; see scan_links
        except PermissionError:
            r = rel(p)
            if r not in _walk_errors:
                _walk_errors.append(r)
            continue
        for i, kind, tgt in link_targets_in(text):
            if kind != "wiki":
                continue
            t = tgt.strip().lower()
            if t.startswith(("reference-", "feedback-", "project-", "user-")):
                findings.append(("memory-slug", f"{rel(p)}:{i+1}", tgt))
                continue
            t_noext = t[:-3] if t.endswith(".md") else t
            resolved = (t_noext in relset) if "/" in t_noext else (t_noext in stems)
            if not resolved:
                findings.append(("broken-link", f"{rel(p)}:{i+1}", tgt))
        for i, tgt in _table_pipe_findings(text):
            findings.append(("table-pipe", f"{rel(p)}:{i+1}", tgt))
    if _walk_errors:   # recorded by the live loop above (once recorded and never judged)
        _incomplete("the link graph is complete")
    _lint_report(findings, limit, check="--check" in args)


def _lint_report(findings, limit, check=False):
    # output is context: report every finding's COUNT, but print at most `limit` lines
    from collections import Counter
    by_kind = Counter(f[0] for f in findings)
    if _JSONL:
        _jrec({"v": 1, "cmd": "lint"})
        for kind, loc, tgt in findings[:limit]:
            path, _, line = loc.rpartition(":")
            _jrec({"kind": kind, "path": path, "line": int(line), "target": tgt})
        _jrec({"total": len(findings), "shown": min(len(findings), limit)})
    else:
        for kind, loc, tgt in findings[:limit]:
            out(f"{kind}\t{loc}\t[[{tgt}]]")
        summary = " ".join(f"{k}={v}" for k, v in sorted(by_kind.items()))
        shown = min(len(findings), limit)
        more = f" — {len(findings) - shown} more, raise with --limit N" if len(findings) > shown else ""
        out(f"({len(findings)} findings: {summary or 'none'}; showing {shown}{more})")
    if check and findings:
        # --check: findings are a failure, for CI. Reported first, then refused.
        sys.exit(1)

def cmd_doctor(*args):
    js = _pending_journals()
    if "--rollback" in args or "--discard" in args:
        if not js:
            die("not-found: no pending journal for this vault")
        jdir = js[0]
        if "--discard" in args:
            _journal_done(jdir)
            out(f"discarded journal {os.path.basename(jdir)} (no files restored)")
        else:
            left = _journal_rollback(jdir)   # no `written` info after a crash: restore
            if left:
                die(f"conflict: rollback incomplete — left alone (bytes match neither original nor "
                    f"journal): {', '.join(left)}; journal kept at {jdir}")
            _journal_done(jdir)
            out(f"rolled back journal {os.path.basename(jdir)}; originals restored")
        _log(_out_total); return
    out(f"vault: {VAULT} ({'ok' if os.path.isdir(VAULT) else 'MISSING'})")
    out(f"engine: {'vrust ok' if os.path.exists(VRUST) else 'vrust MISSING (python fallback)'}")
    dirty = _git(["status", "--porcelain"])
    out(f"git: {'clean' if not dirty else f'{len(dirty.splitlines())} dirty paths'}")
    out(f"journals: {'none pending' if not js else 'UNRESOLVED (writes blocked): '
        + _neutralise(_esc(', '.join(os.path.basename(j) for j in js))) + ' — vv doctor --rollback | --discard'}")
    list(md_files())   # a complete walk is what bare-name and id resolution need
    out("unreadable: " + (_neutralise(_esc(", ".join(_walk_errors[:10]))) + " (bare-name and id lookups: writes refuse, reads warn, until readable)"
                          if _walk_errors else "none"))
    try:
        with open(METRICS, "a"):
            pass
        out("metrics: writable")
    except OSError:
        out("metrics: NOT writable")
    if js:
        _log(_out_total, 4, "dirty"); sys.exit(4)

CMDS = {
    "outline": cmd_outline, "read": cmd_read, "head": cmd_head, "resolve": cmd_resolve,
    "patch": cmd_patch, "appendsec": cmd_appendsec, "append": cmd_append,
    "set": cmd_set, "unset": cmd_unset, "new": cmd_new,
    "backlinks": cmd_backlinks, "links": cmd_links, "orphans": cmd_orphans,
    "board": cmd_board, "tags": cmd_tags, "props": cmd_props, "changed": cmd_changed, "batch": cmd_batch,
    "unresolved": cmd_unresolved, "templates": cmd_templates, "prepend": cmd_prepend, "trash": cmd_trash,
    "search": cmd_search, "daily-append": cmd_daily_append,
    "show": cmd_show, "deadends": cmd_deadends, "impact": cmd_impact,
    "rename": cmd_rename, "move": cmd_move, "lint": cmd_lint, "doctor": cmd_doctor, "index": cmd_index,
}

# Per-command "next" for an arity miss. The generic pointer (the no-args usage
# line) is right and unhelpful: `read` arity misses (no note, or a note with
# no section — the sink cannot tell the two apart) were 9 of 228 read calls
# at the moment of the 2026-09-02 pilot read-out (8 of 226 before that
# day's own probing) — counts over the pilot register's INTERACTIVE rows, i.e.
# after its contamination filter removed the 1,938 machine-paced/synthetic
# rows of the 2026-08-27 bursts (383 of them post-stamping and unmarked; the
# raw sink is 159 reads higher; `bench/pilot_report.py --since
# 2026-08-26T21:06 --until 2026-09-02T10:00` re-derives the 228, and the 9 is
# the op=read, kind=usage rows in that window — the report aggregates error
# kinds across ops). The honest next step is the
# outline — with the note the caller already named.
def _next_read(args):
    if args:
        return f"vv outline {_q(args[0])}"
    return "vv outline NOTE"

def _table_operands(cmd):
    """The REQUIRED operand placeholders of a command, from COMMAND_TABLE:
    tokens up to the first optional group `[…]` or stdin marker `<…`. That
    keeps brackets and redirects out of a `next:` line — a copied
    `vv patch NOTE SEC SHA8 <stdin` would redirect from a file named stdin."""
    for c in COMMAND_TABLE:
        if c["name"] == cmd:
            ops = []
            for tok in c["args"].split():
                if tok[0] in "[<-":     # optional group, stdin marker, or a flag: no operand slot
                    break
                ops.append(tok)
            return ops
    return []

def _next_from_table(cmd, args):
    """A RUNNABLE next step for an arity miss: the caller's own operands,
    shell-quoted, in the slots they filled; placeholders for the rest. Too
    many arguments with no flag among them is almost always an unquoted TEXT
    or VALUE (`vv append A hello world` — 4 of the pilot's append misses), so
    the surplus is joined into the last slot as one quoted argument."""
    ops = _table_operands(cmd)
    if not ops:
        return f"vv {cmd}"          # optional-only command: the bare form is the runnable one
    args = list(args)
    if _surplus_slot(ops, args):
        # only a free-text last slot may absorb the surplus; `props KEY [FOLDER]`
        # must not fold a folder into the key
        head = [_q(a, ops[i]) for i, a in enumerate(args[:len(ops) - 1])]
        return " ".join(["vv", cmd] + head + [_q(" ".join(args[len(ops) - 1:]), ops[-1])])
    filled = []
    for i, ph in enumerate(ops):
        if i < len(args) and not _is_flag(args[i]):
            filled.append(_q(args[i], ph))
        else:
            filled.append(ph)
    return " ".join(["vv", cmd] + filled)

def _surplus_slot(ops, args):
    """True when the surplus positionals should be joined into the last slot:
    more args than operands, no flag among them, and a free-text last slot
    (TEXT/VALUE) — `props KEY [FOLDER]` must not fold a folder into the key.
    One predicate for the next step AND its parenthetical hint, so the two
    cannot contradict each other."""
    return bool(ops) and len(args) > len(ops) and not any(_is_flag(a) for a in args) and ops[-1] in ("TEXT", "VALUE")

def _wants_section(args):
    return any(a == "--section" or a.startswith("--section=") for a in args)

def _next_append(args):
    # `--section` is not a flag append has; the section variant is appendsec
    if _wants_section(args):
        note = _q(args[0]) if args and not _is_flag(args[0]) else "NOTE"
        return f"vv appendsec {note} SEC TEXT"
    return _next_from_table("append", args)

# read/patch: the honest next step is the outline — with the note the caller
# already named — because SEC (and patch's SHA8) come from it.
# set: a malformed KEY slot (`set T a=1 b=2`) answers the help, not the
# surplus-joined `vv set T a=1 'b=2'` that would write the junk key itself.
ARITY_NEXT = {"read": _next_read, "patch": _next_read, "append": _next_append, "set": _next_set}   # runnable, per the `next:` contract

def _arity_hint(cmd, args):
    """Parenthetical BEFORE `— next:` (the next line itself stays a bare command)."""
    if cmd == "append" and _wants_section(args):
        return " (append has no --section; append inside a section is appendsec)"
    if cmd == "set" and len(args) >= 2 and not _fm_key_ok(args[1]):
        return " (KEY and VALUE are separate arguments; one key per call)"
    ops = _table_operands(cmd)
    if _surplus_slot(ops, args):
        return f" ({ops[-1]} is one argument; quote it)"
    return ""

# Words the pilot week typed that are not commands but name a real one.
# `journal` (two rows, one double-logged attempt, before 2026-09-02): journals
# are surfaced and resolved by `doctor`. An alias wins over the edit-distance
# hint, which could never reach it.
CMD_ALIASES = {"journal": "doctor"}

def _check_arity(cmd, fn, args):
    """Positional-arg validation at the boundary, so an INTERNAL TypeError is a
    defect (traceback), never mislabeled as user error (review 2026-08-26)."""
    # append takes *rest so it can accept a conditional 3rd operand (a SEC
    # that resolves dispatches to appendsec) without a TypeError — the code
    # object alone can't express "2 or 3", so the boundary check is hand-written
    # here and the reported arity stays 2, since 3 is a conditional acceptance
    # cmd_append itself adjudicates, not a second official arity.
    if cmd == "append":
        if len(args) not in (2, 3):
            nxt = ARITY_NEXT[cmd](args) if cmd in ARITY_NEXT else _next_from_table(cmd, args)
            die(f"usage: append takes 2 positional args, got {len(args)}{_arity_hint(cmd, args)}", nxt=nxt)
        return
    # read's *rest carries the optional SEC in its three spellings (positional,
    # --section, --hash), so the code object cannot express the ceiling either:
    # varargs alone would advertise "1+" while the tail is adjudicated by
    # _peel_read_flags, which refuses a second selector by name, not by count.
    if cmd == "read":
        if not 1 <= len(args) <= 3:
            die(f"usage: read takes 1-3 positional args, got {len(args)}{_arity_hint(cmd, args)}",
                nxt=ARITY_NEXT[cmd](args))
        return
    # read arity off the code object directly: importing inspect costs ~4.4 ms
    # on EVERY command for the same three facts (Codex perf review 2026-08-27)
    code = fn.__code__
    pos_n = code.co_argcount
    var = bool(code.co_flags & 0x04)          # CO_VARARGS
    req = pos_n - len(fn.__defaults__ or ())
    # rename/move/trash carry *args for the --apply tail only: their operand
    # count is exact, and _relocate_tail refuses extra positionals — so the
    # message must not advertise "2+" (a wording that contradicts the refusal
    # the next call would get)
    hi = None if var else pos_n
    if len(args) < req or (hi is not None and len(args) > hi):
        exact_tail = cmd in _RELOCATE               # the *args tail is flags-only, never operands
        want = str(req) if exact_tail else (f"{req}+" if hi is None else (str(req) if req == hi else f"{req}-{hi}"))
        nxt = ARITY_NEXT[cmd](args) if cmd in ARITY_NEXT else _next_from_table(cmd, args)
        die(f"usage: {cmd} takes {want} positional args, got {len(args)}{_arity_hint(cmd, args)}", nxt=nxt)

VERSION_FALLBACK = "3.4.0"  # used only when VERSION is absent (bare-file deploys)

def _version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return VERSION_FALLBACK

USAGE_LINE = "usage: vv COMMAND [ARGS] — next: vv --help for the command list"

_LIMIT = None  # set from a global --limit N in main(); enumerators honor it
_JSONL = False  # set from a global --jsonl in main(); python owns this surface

def _jrec(obj):
    out(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

def _list_out(rows, total, noun, cmd=None, fmt=None):
    """Emit an enumerator's entries + count trailer, honoring --limit/--jsonl.

    rows: list of dicts (the --jsonl records); fmt(row) renders the default
    text line (defaults to the row's "path"). total may exceed len(rows) even
    without --limit (tags --counts shows the top 40 while the trailer counts
    every distinct tag) — the trailer always reports the true total, and
    truncation is announced, never silent. Under --jsonl the stream is
    {"v":1,"cmd":..} · one record per row · {"total":N,"shown":K}."""
    fmt = fmt or (lambda r: r["path"])
    shown = rows if _LIMIT is None else rows[:_LIMIT]
    if _JSONL:
        _jrec({"v": 1, "cmd": cmd or noun})
        for r in shown:
            _jrec(r)
        # "total" keeps the text trailer's semantics (notes for props, distinct
        # tags for tags), so its units can differ from "shown" — truncation is
        # therefore an EXPLICIT field, never an inference from shown < total.
        tr = {"total": total, "shown": len(shown)}
        if _LIMIT is not None and len(rows) > _LIMIT:
            tr["truncated"] = True
        _jrec(tr)
        return
    for r in shown:
        out(fmt(r))
    if _LIMIT is not None and len(rows) > _LIMIT:
        out(f"({len(shown)} of {total} {noun})")
    else:
        out(f"({total} {noun})")


# Declarative command table — the single source --generate renders from. The
# gate pins it equal to CMDS in both directions, so generated docs can neither
# describe a command the dispatcher lacks nor miss one it has.
COMMAND_TABLE = [
    {"name": "outline",      "args": "NOTE",                    "summary": "section map: id, level, title, bytes, sha8 anchor"},
    {"name": "read",         "args": "NOTE [SEC | --section SEC | --hash SHA8]", "summary": "one section by id, title, prefix or content sha8; bare NOTE is a budgeted show"},
    {"name": "show",         "args": "NOTE [--max-bytes N] [--from SEC]", "summary": "budgeted read with a continuation token"},
    {"name": "head",         "args": "NOTE",                    "summary": "frontmatter only"},
    {"name": "resolve",      "args": "NAME",                    "summary": "name to vault-relative path"},
    {"name": "search",       "args": "TERMS [--k N] [--w CHARS] [--files]", "summary": "ranked full-text; --files prints paths only"},
    {"name": "patch",        "args": "NOTE SEC SHA8 <stdin",    "summary": "replace one section, compare-and-swap on its sha8"},
    # args stays "NOTE TEXT", not "NOTE [SEC] TEXT": _table_operands stops at
    # the first "[" token, so an optional SEC group there would drop TEXT
    # from the operand list and break the next: hint _next_from_table builds
    # for a 2-operand arity miss (pinned by tests/test_affordance.py) — the
    # 3-operand form is documented in the summary instead.
    {"name": "append",       "args": "NOTE TEXT",               "summary": "append at end of note, or inside SEC when given (CAS-guarded) -- 3-operand form: NOTE SEC TEXT"},
    {"name": "appendsec",    "args": "NOTE SEC TEXT",           "summary": "append inside a section (CAS-guarded)"},
    {"name": "prepend",      "args": "NOTE TEXT",               "summary": "insert after frontmatter (CAS-guarded)"},
    {"name": "set",          "args": "NOTE KEY VALUE",          "summary": "frontmatter field flip, body untouched"},
    {"name": "unset",        "args": "NOTE KEY",                "summary": "remove a frontmatter field"},
    {"name": "new",          "args": "PATH [--template T] [--KEY VALUE ...]", "summary": "create from a vault template"},
    {"name": "daily-append", "args": "TEXT",                    "summary": "append inside today's standup Today section"},
    {"name": "rename",       "args": "NOTE NEWNAME [--apply [SHA8]]", "summary": "link-aware journaled rename; dry-run by default"},
    {"name": "move",         "args": "NOTE FOLDER [--apply [SHA8]]",  "summary": "link-aware journaled move; dry-run by default"},
    {"name": "trash",        "args": "NOTE [--apply [SHA8]]",   "summary": "journaled removal to .trash/; reports links that will break"},
    {"name": "backlinks",    "args": "NOTE",                    "summary": "notes linking here"},
    {"name": "links",        "args": "NOTE",                    "summary": "outgoing wiki links"},
    {"name": "impact",       "args": "NOTE",                    "summary": "blast radius before a refactor"},
    {"name": "orphans",      "args": "[FOLDER]",                "summary": "nothing links in"},
    {"name": "deadends",     "args": "",                        "summary": "nothing links out"},
    {"name": "unresolved",   "args": "",                        "summary": "wiki links whose target resolves to no note"},
    {"name": "board",        "args": "FOLDER [k=v ...]",        "summary": "frontmatter table with filters"},
    {"name": "tags",         "args": "[--counts]",              "summary": "tag census"},
    {"name": "props",        "args": "KEY [FOLDER]",            "summary": "one frontmatter field across notes"},
    {"name": "templates",    "args": "",                        "summary": "list template stems (ambiguity-marked)"},
    {"name": "changed",      "args": "--since <epoch|ISO>",     "summary": "paths changed since a timestamp"},
    {"name": "batch",        "args": "< ops.jsonl",             "summary": "JSONL read-ops on stdin, one process"},
    {"name": "lint",         "args": "[--quick [--check]]",     "summary": "broken links and render breaks; --check exits 1 on findings"},
    {"name": "index",        "args": "[--rebuild]",             "summary": "index status or a forced rebuild"},
    {"name": "doctor",       "args": "[--rollback | --discard]", "summary": "vault/engine/journal status; journal recovery"},
]

GLOBAL_FLAGS = [
    ("--vault PATH", "target vault (VV_VAULT)"),
    ("--limit N", "cap any enumerator at N entries; trailer announces truncation"),
    ("--jsonl", "opt-in JSON Lines output; structured errors on stderr"),
    ("--version", "print the version"),
    ("--generate KIND", "man | complete-bash | complete-zsh | complete-fish"),
]

def _generate(kind):
    if kind == "man":
        L = [".TH VV 1 \"\" \"vv " + _version() + "\" \"vv manual\"",
             ".SH NAME", "vv \\- fast, terse, agent-friendly CLI for Obsidian vaults",
             ".SH SYNOPSIS", ".B vv", "[\\fIGLOBAL FLAGS\\fR] \\fICOMMAND\\fR [\\fIARGS\\fR]",
             ".SH COMMANDS"]
        for c in COMMAND_TABLE:
            L += [".TP", f"\\fB{c['name']}\\fR {c['args']}".rstrip(), c["summary"]]
        L += [".SH GLOBAL FLAGS"]
        for f, d in GLOBAL_FLAGS:
            L += [".TP", f"\\fB{f}\\fR", d]
        L += [".SH EXIT STATUS",
              "0 ok; 1 not-found/usage; 3 stale hash or drifted plan; 4 pending journal; 5 not UTF-8."]
        print("\n".join(L)); return
    names = " ".join(c["name"] for c in COMMAND_TABLE)
    if kind == "complete-bash":
        print(f'complete -W "{names}" vv'); return
    if kind == "complete-zsh":
        L = ["#compdef vv", "local -a cmds", "cmds=("]
        for c in COMMAND_TABLE:
            L.append(f"  '{c['name']}:{c['summary'].replace(chr(39), chr(39)+chr(92)+chr(39)+chr(39))}'")
        L += [")", "_describe 'command' cmds"]
        print("\n".join(L)); return
    if kind == "complete-fish":
        L = [f"complete -c vv -f -n '__fish_use_subcommand' -a {c['name']} -d '{c['summary'].replace(chr(39), '')}'"
             for c in COMMAND_TABLE]
        print("\n".join(L)); return
    die(f"usage: unknown --generate kind '{kind}'", nxt="vv --generate man|complete-bash|complete-zsh|complete-fish")

def main():
    global VAULT, _VAULT_REAL, _op
    a = sys.argv[1:]
    if a and a[0] in ("--version", "version"):
        print(f"vv {_version()}"); sys.exit(0)
    if a and a[0] == "--generate":
        if len(a) < 2:
            die("usage: --generate needs a kind", nxt="vv --generate man|complete-bash|complete-zsh|complete-fish")
        _generate(a[1]); sys.exit(0)
    if "--jsonl" in a:
        global _JSONL
        _JSONL = True
        a = [x for x in a if x != "--jsonl"]
    if "--limit" in a:
        i = a.index("--limit")
        if i + 1 >= len(a) or not a[i + 1].isdigit() or int(a[i + 1]) < 1:
            die("usage: --limit requires a positive integer")
        global _LIMIT
        _LIMIT = int(a[i + 1])
        a = a[:i] + a[i + 2:]
    if "--vault" in a:
        i = a.index("--vault")
        if i + 1 >= len(a):
            die("usage: --vault requires a path")
        VAULT = os.path.abspath(os.path.expanduser(a[i + 1]))
        if not os.path.isdir(VAULT):
            die(f"not-found: vault directory {VAULT}")
        os.environ["VV_VAULT"] = VAULT   # rust engine subprocesses inherit it
        _VAULT_REAL = os.path.realpath(VAULT)
        a = a[:i] + a[i + 2:]
    if not a:
        # One line, stderr, exit 1: an accidental bare `vv` in an agent loop
        # must not cost the full help catalog (spec rev 2, 2026-08-27).
        sys.stderr.write(USAGE_LINE + "\n"); sys.exit(1)
    _op = a[0]   # real command, even when --vault preceded it
    if a[0] in ("--help", "-h", "help"):
        # a NOTE literally named "--help" is unreachable through this spelling
        # (it always prints global help); address it as "./--help" instead.
        print(__doc__.rstrip()); sys.exit(0)
    fn = CMDS.get(a[0])
    if not fn:
        alias = CMD_ALIASES.get(a[0])
        sugg = [alias] if alias else suggest_names(a[0], [c + ".md" for c in CMDS], n=1)  # same tiered ranking notes get
        hint = f" (did you mean: {sugg[0]})" if sugg else ""
        die(f"usage: unknown command {a[0]}{hint}", nxt="run vv --help for the command list")
    # Per-command help, ahead of _check_arity: a `--help`/`-h` request must
    # never need real operands to answer (previously reached the arity check
    # first and answered "usage: read takes 2 positional args, got 1").
    if a[1:2] and a[1] in ("--help", "-h"):
        for c in COMMAND_TABLE:
            if c["name"] == a[0]:
                out(f"vv {c['name']} {c['args']}".rstrip() + f"\n  {c['summary']}")
                _log(_out_total)
                sys.exit(0)
    _check_arity(a[0], fn, a[1:])
    fn(*a[1:])
    _log(_out_total)


if __name__ == "__main__":
    main()
