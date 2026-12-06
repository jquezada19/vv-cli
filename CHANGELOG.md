# Changelog

Notable changes to `vv`. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html), where
the public API is the **CLI surface**: command names, flag names, output shape,
and exit codes. A change that makes existing output unparseable, or that
changes an exit code, is a major change.

An input that was refused (exit 1) and now succeeds (exit 0) is an addition,
not an exit-code change, and is MINOR. A documented non-zero exit that moves to
a different non-zero exit, or a success that becomes a refusal, is MAJOR.

## [Unreleased]

### Changed

- **Stage 1f native write forms (`append NOTE SEC TEXT`, `prepend`,
  `daily-append`, `new`).** The native entry now serves 3-operand section
  appends (delegating under the canonical outline ID and logging
  `op="appendsec", sel="id"`, eliminating the Python hand-off bucket for
  3-arg `append`), `prepend` (preserving BOM, CRLF, and closing `---` without
  a trailing newline), `daily-append` (Today H2 including H3 sub-headings,
  EOF fallback, CRLF preservation, unreadable `Standups/` refusal, and
  `sel="today"|"eof"` metrics), and `new` (flag/property validation,
  vault-containment and `exists:` checks, recursive template matching with
  exact-beats-prefix and subfolder ambiguity refusals, unterminated
  frontmatter guard, and ordered `--KEY VALUE` application). Also keeps
  native atomic writes owner-only (`0600`, matching Python's `mkstemp`),
  escapes literal vault paths in Python's `glob` lookups (`new`,
  `daily-append`, `templates`), and defers Python's `new` parent-directory
  creation until after template validation so refused calls leave no orphan
  directories. Deliberate hand-offs remain for CAS conflict retry (deferred
  to D9), glob metacharacters/leading `.`/`/`/symlinked or `.md`-named
  directories in `new --template`, and glob metacharacters/`/`/non-UTF-8 in
  `VV_TODAY`. Golden vector split moves from `190 native / 30 hand-off / 0
  divergent` (`220` cases across `20` files) to `218 native / 27 hand-off / 0
  divergent` (`245` cases across `23` files).
- **Stage 1d + 1e native refusals and unknown-command suggestions.** The native
  entry now words section refusals (`not-found: no section`, `ambiguous:` by
  title/prefix/content sha8), `dirty:` pending-journal refusals (exit 4,
  ignoring dotfiles and honouring empty `VV_JOURNAL_ROOT`), `utf8:` (exit 5)
  and `refused: cannot read` note-read refusals, `read` selector/flag usage
  refusals, `show --from` missing-section refusals, `patch` H0-frontmatter and
  stale-hash (exit 3) refusals, `set`/`unset` refusals (bad key, block scalar
  including trailing U+001C, no frontmatter, no key) plus non-ASCII `set` keys,
  and `usage: unknown command` with alias (`journal` → `doctor`) and `difflib`
  suggestions. Golden vector split moves from `159 native / 55 hand-off / 0
  divergent` to `190 native / 30 hand-off / 0 divergent`.

## [3.4.0] — 2026-12-06

MINOR. No documented exit code moves. `lint --quick --check` can now exit 1 on
a vault that passed under 3.3.0 when a path-qualified wikilink names the wrong
folder; this is judged a defect repair, not a surface change, because exit 1
still means findings and those links were already broken. The release also adds
multi-line YAML block-list parsing for frontmatter queries in both engines,
closes every remaining golden divergence between the native and python engines
(0 recorded divergences), wires native `difflib` suggestions into the Rust
resolver, and speeds up native scans.

### Added

- **Multi-line YAML block lists in frontmatter queries (`board`, `props`,
  `tags`, and `impact`).** Indented `- item` lines under an empty-value `key:`
  are now parsed and joined with `", "` on both engines, without misreading
  block scalars (`|` / `>`) or nested maps under a key (a list of maps such as
  `- a: 1` is still read as text). Empty items with whitespace after the dash
  (`- ""`, `-   `) are skipped rather than terminating the list, while a bare
  `-` with no trailing whitespace ends the list. Bumps the SQLite index
  `PARSER_VERSION` from `2` to `3` so existing caches rebuild automatically.

### Changed

- **The Rust resolver now ranks ASCII `not-found:` suggestions natively.**
  Wired `vrust/src/difflib.rs` into `readpath::resolve` so native commands in
  their plain form answer similarity-ranked `did you mean:` suggestions without
  handing off to python (`--jsonl`, reads over unreadable directories, and
  python-only commands still hand off). The golden vector split moves from
  `141 native / 70 hand-off / 3 divergent` to `159 native / 55 hand-off / 0
  divergent`.
- **Native scan, cache, search, and query performance (byte-for-byte parity).**
  Single-walk parallel `walk_and_stat` (`File::open` + `f.metadata()`) feeding
  `cache::links_map_with_disk`; parallel cache rebuild, incremental
  racily-clean checks, uncached graph scans, and `linkscan` (with fail-closed
  worker joins); single-pass byte-level `active_links_lines` lexer shared with
  `linkscan`; streaming `.vvidx` TSV parsing (`Cow` escape/unescape) and
  chunked SHA-256; targeted backlink candidate filtering with zero-alloc ASCII
  case-insensitive matching; precomputed ASCII Boyer-Moore-Horspool `search`
  with single-read bounded top-`k` retention; 1 KB `BufReader`, reused line
  buffer, and ASCII key fast path in `query.rs`.

### Fixed

- **Closed all 3 remaining golden divergences**
  (`tests/golden/known-divergences.jsonl` is now empty): native `patch` now
  echoes the caller's section selector (`sid`) in confirmation output (for
  example `patched Details in Hub.md` instead of `patched H2 in Hub.md`,
  matching python), and native `search` normalises `\r\n` and lone `\r` to `\n`
  in snippets.
- **Path-qualified wikilinks in `unresolved` and `lint --quick`.** Targets
  containing `/` are now checked against exact vault-relative paths (including
  `Templates/`) in `unresolved` and both indexed and live `lint --quick`,
  matching `link_matches` instead of passing whenever a matching basename
  existed in another folder. *`lint --quick --check`: 0 → 1 when such a broken
  link is present.*

## [3.3.0] — 2026-11-20

MINOR. No documented exit code moves. Several calls that exited 0 are now
refused, and each is judged a defect repair, not a surface change: every one
either wrote something the caller did not ask for or answered a question it
had not understood (`append NOTE --vault` appended the text `--vault`;
`--vault /does/not/exist tags` printed `(0 tags)`). The rest of the release
moves refusals from the python engine to the native entry with their bytes
and exit codes unchanged, and makes common lookups cheaper.

### Changed

- **A reference that cannot be resolved is refused without starting python.**
  `escape:` (a typed path, or a note found by name or id, that leaves the
  vault), `ambiguous:` (a duplicated basename or id), and the write refusal
  `refused: cannot prove … — unreadable: …` over a directory that cannot be
  listed are now worded by the native entry, byte for byte as python words
  them; so is `not-found:` when three note names contain the missed one. The
  `#id` spelling resolves natively. A `not-found:` whose suggestions need
  similarity ranking, and a read over an unreadable directory (which answers
  with a warning), are still python's.
- **A `VV_VAULT` that is not valid UTF-8 no longer redirects native commands
  to the default vault.** The native entry dropped such a value and used
  `~/Documents/Obsidian Vault`, so a write could land in the wrong vault. The
  call is now python's, which keeps the path byte for byte.
- **The pending-journal gate uses python's key on a case-insensitive volume.**
  With the vault named in a different case than on disk, the native entry
  looked for journals under another key and could write past a pending one.
- **A typed path with `..` in it is shown as python shows it.** `vv resolve
  Area/../Hub` printed `Area/../Hub.md` natively and `Hub.md` in python; `set`,
  `unset`, `append`, `appendsec` and `patch` echoed the same unnormalised
  path. All print the normalised path now.
- **A bare ticket id no longer costs a second engine.** `vv outline 24995`
  found no exact basename natively, handed the call to python, and python
  walked the vault again. The native entry now applies the id rule on its own
  walk when exactly one note starts `<digits> - `; zero or several candidates
  and the `#id` spelling are still python's to answer, with the same text.
  Measured on a 3,255-note vault: 1,037 ms → 462 ms (p50 of 15).
- **A search with no hits scans once.** Every zero-hit query was handed to
  python, which scanned again to rediscover the zero. Python is now reached
  only for a quoted multi-word argument (the one case the phrase hint can
  arise) and is told the scan already came back empty (when python is
  launched through a wrapper that is not its direct parent it scans again:
  slower, same answer). Output is unchanged.
  Measured: 262 ms → 99 ms for a one-word miss.

- **`vv read` with the wrong number of operands is answered natively.** The
  refusal (`usage: read takes 1-3 positional args, got N — next: vv outline
  …`, exit 1) used to cost a hand-off to python; the native entry now prints
  the same bytes itself. With a well-formed `--vault` or `--limit` on the
  command line the call still hands off, because python validates those
  first. This is the
  first refusal the native entry words itself.
- **Wrong operand counts are answered natively for every native command.**
  `outline`, `head`, `resolve`, `show`, `patch`, `append`, `appendsec`, `set`,
  `unset`, `links`, `backlinks`, `orphans`, `deadends`, `board` and `props`
  join `read`: the `usage: CMD takes N positional args, got M …` line, its
  hint (an unquoted TEXT or VALUE, `--section` given to `append`, a malformed
  `set` KEY) and its runnable next step are printed by the native entry with
  python's exact bytes, from one operand table. A global flag on the command
  line (`--vault`, `--limit`, `--jsonl`) still hands the call off.
- **A malformed global flag no longer reaches a native command.**
  `vv append NOTE --vault` (no value) appended the literal text `--vault` to
  the note and exited 0, and a `--limit` value python refuses (`+1`) was read
  natively, so the command ran. Both are now python's usage refusal, exit 1,
  with nothing written. The native entry now takes only a `--limit` of 1 to
  18 plain ASCII digits and a `--vault` that names an existing directory as
  written; an empty or `~` vault path, a path that is not a directory, and
  any other `--limit` spelling are python's to judge. That also ends three
  wrong answers: `--vault ''` used the default vault instead of the working
  directory, `--vault '~'` was not expanded, and a `--vault` that does not
  exist answered an empty success. *Success → refusal.*
- **A search term that looks like a flag stays a search term.** Through the
  python entry with the scanner built, a term or split phrase word spelled
  `--limit`, `--vault` or `--jsonl` (or a leading `--help`) was re-read as a
  flag by the scanner; python now runs such a search itself.
- **`vv search` with no query says what python says.** The native entry
  printed `error: no query`; it now prints `usage: search needs a query —
  next: vv search <terms> [--k N] [--w CHARS]`, exit 1 as before.
- **An argument that is not valid UTF-8 no longer crashes the native entry.**
  It is handed to python byte for byte, and python answers such a call itself
  instead of delegating the scan back (the same when the vault's own path is
  not valid UTF-8). A native process that python started never hands a call
  back to python; it refuses, so the two engines cannot call each other
  without end. `VV_FROM_PY` now carries python's pid and is believed only
  from the parent process.
- **`patch` refuses a body it could not read.** A read error on stdin used to
  forward whatever bytes had arrived, which python could apply as a shorter
  section; it is now `io: could not read the replacement body from stdin`,
  exit 1, with the note untouched.
- **The post-stdin `patch` hand-off finds python like every other hand-off.**
  It honours `VV_PYTHON` and the packaged layout, prints the `engine:` line
  when the interpreter cannot be started, and no longer falls back to a
  `vv.py` in the current directory.

### Added

- **`bench/bench.py` measures ripgrep too**, when it is installed, for the
  search and backlinks rows: it is what most agent harnesses search with.
  The README's benchmark table is re-measured with it, and the README is
  reorganised (quick start, an agent section, engine and test detail moved to
  `docs/architecture.md` and `docs/verification.md`).
- **A Rust port of `difflib.get_close_matches`** (`vrust/src/difflib.rs`),
  matched against CPython on 2,571 recorded vectors. Nothing calls it yet: it
  is groundwork for wording every `not-found:` suggestion natively, and has
  no effect on this release's behaviour.
- **Metrics row fields.** `ref` says how the NOTE operand was addressed
  (`path`, `name`, `id`). A row python writes after the native entry declined
  carries `fb: 1`, and its `ms` is measured from the native process start, so
  it covers the native share and interpreter start-up (it used to cover
  python's share only, which under-reported every hand-off). The start time
  is an environment value believed only when it is less than a minute old.
- **A typed path that leaves the vault is refused before any name matching.**
  With a symlink `42` pointing outside the vault and a note `42 - Good.md`,
  the native entry declines and python answers `escape:`, as it does for
  every other escaping path.

### Fixed

- **`patch` on the preamble of a BOM-prefixed note deleted its frontmatter.**
  The refusal for a preamble that holds frontmatter compared the first line to
  `---` literally, so a byte-order mark hid the block and the patch replaced
  the YAML (and the mark) with body text, exit 0. Both engines now refuse it
  like any other frontmatter preamble. *Success → refusal (exit 1).* The test
  is now "the note has a terminated frontmatter block", so a preamble that
  merely opens with a `---` rule and never closes it is body and patches
  (it was refused before).
- **`set` into an empty frontmatter block stacked a second block on it.**
  `---` directly followed by `---` was not recognised as frontmatter, so
  `set k v` wrote `---`/`k: v`/`---` above the existing pair. The key is now
  written inside the block, in the block's own line-terminator style, on both
  engines, including when a later `---` appears in the body. `unset` on an
  empty block now answers `no key` where it answered `no frontmatter` (exit 1
  either way). `new` with such
  a template dropped the property; it now writes it.
- **`new --KEY VALUE` rewrote a template body line.** The property was matched
  anywhere in the template, so a body line starting `KEY:` was replaced and no
  property was created. Properties are now matched inside the frontmatter
  only, and a missing one is inserted there. A template whose opening `---`
  never closes is refused when property flags are given (it used to take a
  replacement anywhere in the text and silently drop a new key).
  *Success → refusal (exit 1) for that template.*
- **The plan digest did not cover the source note.** `rename`, `move` and
  `trash` hashed the files that link to the note but not the note itself, so
  `--apply <digest>` accepted a plan after the note's bytes had changed. The
  source bytes are now part of the digest. Plan ids differ from 3.2.0 for the
  same vault state. *Success → refusal (exit 3) for a drifted source.* A
  source that cannot be read for the digest is refused (`unreadable: …`,
  exit 1); such a note could previously be planned and moved unread.
- **`search --k` / `--w` with a missing or non-numeric value.** The python
  entry died in a traceback; the native entry silently used the default. Both
  now answer `usage: search --k takes a non-negative integer of at most 18
  digits … — next: vv search --help`, exit 1. The accepted spelling is an optional `+` and ASCII
  digits with at most 18 significant digits, identical in both engines. *Native: success → refusal.*

## [3.2.0] — 2026-10-10

MINOR: no documented exit code moves. Two refused inputs become accepted
(`board --KEY VALUE`, `board --KEY=VALUE` where the key was being read
literally) and one silently-wrong answer becomes right. Measured motivation:
a one-line `appendsec` on a mixed CRLF/LF note rewrote every LF line to CRLF
(438 lines for one insert); the live-vault round-trip suite was red on that
note while CI stayed green because the fixture vault had no such note; the
adoption report printed 100% for eight days after its denominator hook was
retired.

### Fixed
- Writes preserve every byte outside the edited span, both engines. Inserted
  lines take the terminator of the nearest terminated neighbour; `patch`
  aligns the unchanged head and tail of a section so a read→patch round-trip
  is a byte no-op on any mix; `set`/`unset`/`new` replace only the edited
  frontmatter line; `append`/`daily-append`/`prepend` take the terminator of
  the line they attach to, and a multi-line payload's own `\r\n`/`\n` are
  normalised to that choice. All-LF and all-CRLF notes produce byte-identical
  output to 3.1, with three deliberate exceptions, each pinned by an oracle
  case: `prepend` on a note whose closing `---` is the last bytes writes
  `---\ntop\n` instead of the corrupt `---top\n`; a payload ending in `\n`
  appended to a section that reaches an unterminated EOF keeps the file
  unterminated; `\r\n` inside a payload written to an LF note becomes `\n`.
  `read` still prints CR-stripped text; the sha8 preimage is unchanged.
- `board FOLDER --KEY=VALUE` no longer returns zero rows with exit 0 (the key
  was taken literally, dashes included).

### Added
- `board FOLDER --KEY VALUE` and `--KEY=VALUE` as aliases of `KEY=VALUE`
  (leading dashes fold into the key); a bare `--KEY` with no value, or whose
  next token is itself a flag, is a usage refusal with a runnable `next:`.
  A positional global-flag name as a key (`limit=5`) still filters on that
  frontmatter key, as before.
- `tests/test_eol_preserve.py`: a literal expected-bytes oracle (32 cases) run
  through the Python entry, the native binary, and the native binary with the
  Python fallback made impossible, so a native regression cannot pass by
  delegating. Mixed-ending notes in the CI fixture vault and the write-parity
  suite; the live-vault end-to-end harness moves to bytes I/O.
- `bench/pilot_report.py`: a day with vv rows and no legacy row of any kind
  prints `n/a (denominator dark …) — FAIL` and fails the adoption criterion;
  the hook's daily heartbeat row counts as coverage, not as an op; the sha8
  selector criterion is recorded as failed for 3.1 and retired for 3.2.

## [3.1.0] — 2026-09-17

MINOR: every behaviour change below turns a refused input into a success, or
adds a field; no documented exit code moves. Measured motivation: two weeks of
agent usage (2026-09-02 → 2026-09-16) in which `read` failed 36% of the time on
selector shapes the tool did not accept, `append` was used as a section append,
`daily-append` landed in the wrong section, and per-command `--help` hit the
arity check. The earlier "copy-runnable `next:` hint" fix was measured as a
no-op on recovery; these changes remove the error classes instead.

### Added
- Section selectors, both engines, one order: `Hn` id → `(preamble)` →
  leading `#`s stripped → unique exact title → content sha8 (the outline's
  fifth column; identical sections refuse `ambiguous:`; a miss is
  `not-found:`) → unique title prefix (≥ 3 chars, word-boundary hits
  preferred). Applies to `read`, `appendsec`, `patch`.
- `read NOTE --section SEC` / `--section=SEC` / `--hash SHA8` / `--hash=SHA8`;
  bare `read NOTE` is the budgeted `show NOTE`.
- `vv <cmd> --help` / `-h` prints that command's synopsis and summary (exit 0)
  in both entries, before any native handler.
- `append NOTE SEC TEXT` (three operands) appends inside SEC when it resolves,
  on one guarded snapshot; an unresolvable SEC keeps the quoting usage error.
- `daily-append` inserts at the end of the unique `## Today…` H2 block and
  reports `appended to Hn (Today (…)) in <note>`; EOF with an explicit
  `(no Today section — appended at end)` when absent; `ambiguous:` on two
  Today headings or two dated notes; `not-found:` with a runnable `vv new`.
- Metrics rows carry `ver`, `engine` and, on a section resolution, `sel`
  (`id` · `preamble` · `title` · `sha8` · `prefix` · `flag` · `bare`); native
  `search` logs one row per user invocation with emitted bytes.
- `bench/pilot_report.py`: adoption over eligible vault-note ops (raw count
  secondary), friction/protocol error split, per-version blocks, selector
  census, `--criteria` for the pre-registered success table.
- `daily-append` metrics rows carry `sel: today | eof`, naming which landing
  kind the append used; the `--criteria` table's Today-landing row is
  measured from it instead of printing `n/a`.

### Fixed
- `patch` takes a whole-file signature before reading and refuses `stale:`
  on a concurrent edit (both engines); the `(preamble)` alias can no longer
  bypass the frontmatter refusal.
- The 3-operand `append` usage hint no longer drops a TEXT that starts with
  a dash (`- item`).
- Prefix word boundaries are computed on case-folded text, so a fold that
  changes length cannot pick one of two ambiguous headings.
- `bench/pilot_report.py` no longer crashes on a whitespace-only `op` field;
  it groups under `?` like any other op the report can't otherwise name.

## [3.0.0] — 2026-09-16

MAJOR because three refused-tail forms of move/rename/trash moved 0 → 1 and one moved 3 → 1 (see Changed).

Affordance sweep of the five days after 2.0.1 (457 telemetry rows,
2026-09-03 → 2026-09-07, as counted when the sweep was written on
2026-09-07; re-derive with `bench/pilot_report.py --since 2026-09-03 --until
2026-09-08` — the sink kept growing that evening, partly with this change's
own review probes). Three fixes, pinned through both entries by
`tests/test_affordance.py`; two seven-seat review rounds added the rest.

### Added
- Id-prefix resolution: a `NOTE` operand of ASCII digits (`24995`, or the
  quoted `'#24995'`) that matches no exact path or basename resolves to the
  unique note whose basename starts with `24995 - `. Exact delimiter (an
  en-dash, a missing space, or digits mid-name are not matches); exact match
  always wins, for both spellings (a literal `#24995` note wins the `#`
  spelling; a literal `24995.md` wins both); two candidates refuse
  `ambiguous:` with a runnable `next:`; an unreadable directory makes
  uniqueness — and absence — unprovable: a write through the id is
  `refused:` and a read answers with a `warning:`, both naming the
  directory. A filename convention, not link semantics:
  `[[24995]]` stays an unresolved link, and `new 24995` still creates
  `24995.md`. Motivation: 17 not-found rows on 2026-09-03, 9 of them in one
  second, from a `vv set <id> …` loop.

### Changed
Exit-code transitions — CLI surface under this file's header. Whether the
next release is a MAJOR or treats these as bug fixes is the release PR's
call (a four-seat design review split 2–2 on exactly that). Measured by an
A/B of every listed input against 2.0.1, both engines:
- **0 → 1** — `move`/`rename`/`trash` with an extra positional (`vv move A B
  C Dest --apply`), a non-hex token after `--apply` (`--apply abc`), an
  unknown flag (`--force`, `-n`, `--apply=…`), `--apply` twice, or a flag in
  the FOLDER/NEWNAME slot (`vv move A --apply`). Three of these used to
  WRITE: the extra-positional form with `--apply` used note B as the
  destination folder (2026-09-07, four stray folders at the vault root); the
  non-hex form dropped the plan id and applied UNBOUND; `--apply --apply`
  applied unbound too. The rest exited 0 as a dry-run without writing.
- **3 → 1** — junk after a valid plan id (`--apply deadbeef C`): a stale-plan
  refusal is now a usage refusal (the tail is validated before the plan).
- **0 → 3** — an UPPERCASE 8-hex id that does not match the plan
  (`--apply DEADBEEF`): the id was lowercase-only, so uppercase was ignored
  and the apply went ahead unbound; it is now bound and `stale:`.
- **1 → 0** — a bare digit ref that names a unique `NNNNN - Title` note
  (`vv set 24995 status done`), and the `#NNNNN` spelling wherever `NNNNN`
  would have resolved (`'#24998'` → a literal `24998.md`). A script whose
  fallback branch fired on not-found now writes instead.
- **0 → 1** — a bare name whose unique hit is a symlink to a file OUTSIDE
  the vault is `escape:` in both engines, for reads (`head`, `show`, `read`,
  `resolve`) as well as writes. In Python a typed path was always contained
  and only the walk-derived alias was not (`set`/`append`/`patch` through it
  wrote outside the vault); natively a typed path AT THE VAULT ROOT
  escaped too, because the resolver fell through a failed containment into
  the basename walk (a subfolder path already refused in both engines) — so
  that spelling is **0 → 1 natively** as well. Found in review. (The id spelling
  of the same case is `escape:` too, but that is a kind change from
  `not-found:`, exit 1 either way — ids did not resolve before this
  release.)
- **0 → 1 for writes** — a WRITE (`set`/`unset`/`append`/`appendsec`/
  `prepend`/`patch`) through a bare-name or id hit under an incomplete walk
  (an unreadable directory somewhere in the vault) is `refused:` in both
  engines — and so is every op inside `batch`, which is read-only but
  captures each op's stderr and surfaces it only on a non-zero exit, so a
  warning there would be swallowed — the directory may hold a second note, so
  "unique" is unprovable; a bare-name MISS under the same condition is
  `refused:` too (a kind change, exit 1 either way: absence is as
  unprovable). A READ (`head`/`read`/`show`/
  `resolve`/graph commands) answers the visible hit and prints a
  `warning:` line on stderr naming the directory — exit 0, output
  unchanged — because one unreadable directory turning every bare-name read
  into an outage is the larger harm. The warning is escaped and neutralised
  like an error, once per invocation, billed to the metrics row, and under
  `--jsonl` it is a `{"kind": "warning", …}` row, never a bare line. A
  `batch` op's JSON arguments have `\u0000` escaped before dispatch (the
  one byte argv and filenames cannot carry, and the suggestion sentinel).
  `daily-append` under an unreadable `Standups/` is `refused:` instead of
  `not-found:` with "create it" (exit 1 either way). `vv doctor` grows by
  17 bytes on a clean vault (`unreadable: none`). `vv doctor` — the next step both name —
  lists the unreadable directories (its journal and directory lists are
  escaped like an error). A note that cannot be read is `refused:` in the
  error grammar instead of a traceback (pre-existing); an unreadable note
  met by a corpus scan (the link graph, `board`/`props`/`tags`, `deadends`,
  `lint` — whose findings otherwise under-report without a word) is
  recorded like an unreadable directory — the scan warns on a read and
  refuses on a write instead of skipping it silently, in both engines (a rename over one used to rewrite the readable half of the
  backlinks and verify "clean"). A note that is not valid UTF-8 is NOT
  unreadable evidence: the link grammar is ASCII-delimited, so every corpus
  scan in both engines (and the native cache rows) decodes it lossily and
  scans it — one Latin-1 stray must not refuse every relocation in the
  vault; a `rename`/`move` whose backlink lives in such a note is `utf8:`
  (exit 5) at plan time — never a lossy rewrite, never a journal.
  Completeness evidence is refreshed by every walk and by an index sync,
  never carried across a readability change.
  The escaper covers every lone surrogate, so a `batch` argument like
  `\ud800` records its own error instead of killing the batch; `batch`
  flushes each record as it completes. The native link scan reports a note
  it could not read as an unreadable row, so the Python side records it
  whichever engine scanned. The native readability check runs only for the
  graph reads that consume it (a resolver needs names, not contents — an
  open per note would cost the hot path an order of magnitude). The native walk treats a
  directory-iterator error or an unreadable entry type as incomplete, never
  as "a file". The same probe sits in the link graph itself (the basename
  index every link scan goes through), in both engines: a `rename`/`move`/
  `trash` — even by exact path — is `refused:` under the condition
  (**0 → 1**, the rewrite or broken-link report would be planned over a
  partial corpus and still verify "clean"), and a graph READ over the corpus
  (`backlinks`, `impact`, `orphans`, `unresolved`, `deadends`, `lint
  --quick`) answers with the `warning:` instead of silently under-reporting
  over an index that prunes what the walk could not see. `links` reads one
  note and needs no walk; the default `lint` delegates (when the vault ships its own linter) to the vault's own
  linter before the graph is touched. The probe walks once per invocation
  — a walk the command already did is the evidence. Not covered: an
  enumeration that fails mid-listing without a permission error (an I/O
  fault `glob` swallows) is invisible to `daily-append`'s gate.
- A dangling symlink whose name matches is no longer a hit: `not-found:`
  instead of a resolved path followed by a traceback on the read (`head`,
  `set`: exit 1 as before; **`resolve`: 0 → 1**, it used to print the
  dangling path since it never opened the file).

### Fixed
- The relocate tail is a grammar (`--apply` optionally followed by ONE 8-hex
  plan id, nothing else), validated before the note resolves or a plan is
  printed, so a syntax error never reports as `not-found:` and a dry-run never
  previews the wrong move. Short flags (`-h`) count as flags; a name that
  starts with `-` is spelled `./-name`, and the refusal says so.
- The error envelope: `die()` takes the next step as an explicit argument
  (every call that carried an inline ` — next: ` — 26 at 2.0.1 — now passes
  `nxt=`; 41 do at this commit) and never parses it back out of the message,
  so no caller or filesystem token can become the `--jsonl` `next` field
  (three pre-existing sites could: `board`, `orphans`, `props`' folder scope,
  and every `did you mean:` suggestion). The message
  is escaped centrally: every control character (and U+2028/2029) rendered
  as `\n`/`\x1b`-style escapes, a literal ` — next: ` inside a token
  neutralised to convergence over the joined line (the separator overlaps
  itself, and the `did you mean:` join could complete one), so an error is
  always one line and carries exactly one separator. The suggestion line's
  marker is a NUL sentinel no argv or filename can carry. A token that would
  carry a control character or the separator into a runnable next step is
  replaced by its placeholder. "One line" means the error line plus, for a
  name miss, the `did you mean:` line — the only newline the grammar allows,
  and only code can introduce it — and, under an incomplete walk, one
  `warning:` line before the answer or the error. The metrics row bills the bytes actually
  written (the `--jsonl` envelope, not the plain line — pre-existing).
- Arity misses name a runnable next step derived from the command table —
  the caller's own operands, shell-quoted, in the slots they filled
  (`vv set A status VALUE`); surplus arguments with no flag among them are
  joined into a TEXT/VALUE last slot as one quoted argument (`vv append A
  'hello world'`) and otherwise dropped (`vv props status`, never `vv props
  'status Work Items'`); an optional-only command falls back to its bare
  form (`vv orphans`); `append … --section` points at `appendsec`; `patch`,
  like `read`, points at the note's outline. The generic "run vv with no
  args for the command list" pointer is gone from arity errors. Generated
  synopsis text carries no bracket, redirect, or placeholder-in-brackets (a
  quoted operand may: `vv read '[x]'` is correct quoting). `move NOTE` no
  longer advertises "2+" positionals.
- The table entry for `trash` says `[--apply [SHA8]]` — a bare `--apply` was
  always accepted; the synopsis overstated (pinned). `vv --help` grows by
  188 bytes: the corrected synopsis, the one-note-per-call tail rule, and
  the bare-id form of `NOTE` — the operand grammar this release changes.

## [2.0.1] — 2026-09-06

Patch release; also the first tag to exercise the bumped release workflow
(`actions/upload-artifact@v7`, `actions/download-artifact@v8`).

### Fixed
- `_ondisk` (folder-scope respelling) compared entry identity with
  `DirEntry.stat()`, which on Windows reports `st_ino == st_dev == 0` — so
  `samestat` never matched and every scoped `board`/`props`/`orphans` would
  refuse `not-found:` on a folder that exists (latent: no Windows CI; the
  lexical fallback removed in 2.0.0 had masked it). Identity now comes from
  `os.stat(entry.path)`. Pinned by `tests/test_ondisk_identity.py`, which
  simulates the zero-inode entries. Found in review, 2026-09-06.
- A permission failure while resolving a scoped folder is reported against the
  directory that could not be read (`refused: cannot read <dir> while resolving
  <folder>`), not as "cannot list <folder>" — the unreadable directory may be an
  ancestor, and the failing call may be the `stat`, not the listing.

## [2.0.0] — 2026-09-02

The affordance release: a refusal names the next command to run, and a
folder argument means the same thing to both engines. MAJOR because the
**Exit-code change** below moves five cases across three commands from
exit 0 to exit 1 (`props KEY <file>`, `orphans <file>`,
`orphans <missing>`, `orphans <skip dir>`, `board ../x`), which breaks a
script that tested for success — exit codes are part of the CLI surface
under this file's header. Precedent note: 1.1.0 shipped `new --template`
refusing an ambiguous prefix (exit 0 → 1) as a minor; the header rule
applies from this release forward.

Follow-ups from the shadow-pilot read-out (window 2026-08-26T21:06 →
2026-09-02) — the affordance class: vv was right and unhelpful at the same
time.

### Security
- `board FOLDER`'s folder argument now carries the same vault containment as
  every other path argument: `board ../x` is refused (`escape:`) in both
  engines. Before this it walked and printed frontmatter from outside the
  vault. Residual, pre-existing and unchanged here: a symlinked `.md` *file*
  inside a legitimately contained folder is still read by every folder-scoped
  enumerator (`board`/`props`/`orphans`) in both engines (directory
  symlinks are not followed).

### Fixed
- `board FOLDER status open` (a filter without `=`) died as a bare Python
  traceback — exit 1, no usage line, no `next:`, and no metrics row; it is
  now `usage: board filters are KEY=VALUE …` with a runnable `next:`.
- A case- or normalization-variant folder spelling on an insensitive
  filesystem (APFS default): `orphans SUB` or an NFC-spelled `orphans Café`
  over an NFD directory resolved but named no walked path and answered a
  silent `(0 orphans)`, and `orphans GRAPHIFY-OUT` dodged the skip-dir refusal
  into the same silent zero. The python engine now respells the resolved scope
  to its on-disk names, choosing each component by identity among the
  directory's non-symlink entries (candidates narrowed by NFC-casefold first;
  the narrowing can only fall through, never mis-select). The native engine's
  canonicalize (realpath(3) on Darwin) already answered the stored spelling —
  observed and pinned, not a documented contract.
  Known limit, pre-existing and an engine divergence: with a case-variant
  `VV_VAULT` root, the python engine refuses an absolute in-vault path (or a
  symlink whose target uses the stored spelling) as `escape:` — an
  over-refusal, it fails closed — while the native engine, which canonicalizes
  both sides, answers it. Spell `VV_VAULT` as it is on disk. (Index rows a
  scoped query stored under a caller-spelled prefix before this release stay
  until the next unscoped sync; answers are unaffected.)
- The `next:` a file-as-folder or skip-dir refusal prints is shell-quoted, so a
  path with a space is copy-runnable (board's and read's already were).

### Changed
- Environment contract: `VV_VAULT` is normalised lexically (like
  `os.path.normpath`) in BOTH engines before use, so a value containing `..`
  through a symlink names the lexical directory in both — previously python
  and the native engine could address different vaults (known lexical
  divergence: POSIX keeps a leading `//`, the native normalise collapses it
  to `/`). `VV_NO_INDEX` and
  `VV_INDEX_ROOT` now bind the native engine's link cache too (they were
  python-only; README documented them without an engine qualifier), and an
  exported-but-empty value means unset in both engines.
- `journal` (not a command) now hints `did you mean: doctor` — an alias table
  the edit-distance hint could never reach.
- `read NOTE` with no section points at `vv outline <that note>` instead of
  the generic usage line. (The read-out's other `read` bucket — wrong note
  names — already prints `did you mean:` suggestions and is unchanged.)
- `board .` / `board ""` / `props KEY .` / `orphans .` now cover the vault
  root in both engines (they returned zero rows before — `board` on the
  indexed path, `props` on both python paths, `orphans` on every path in
  both engines) and sync the index unscoped
  instead of reparsing every note per call. The `board` walk in both engines
  now skips the same generated directory the index skips (`graphify-out/`),
  so indexed, walk and native answers agree at the root. A skip dir named
  explicitly as the scope — at any depth, by any spelling — IS answered by
  `board`/`props` (its own notes), and `orphans` refuses it with a `next:`
  (those notes are outside the link graph; it printed a silent zero).
  **Exit-code change:**
  `props KEY <file>` and `orphans <file|missing>` are refused (exit 1) like
  `board <file>` in both engines (`props` used to retire that note's index
  row and answer a count; `orphans <missing>` answered a clean zero and
  `orphans <file>` listed the file itself as an orphan, both exit 0).
  `orphans <in-vault symlink>` now resolves the folder in both engines (it
  answered zero).
- Shadow harness (`bench/shadow.py`, `bench/shadow_report.py`): a legacy
  one-liner that *fails* (`grep` exit 2+, anything else non-zero — `grep`
  exit 1 is an answer) is recorded as `legacy-error` and reported as a
  harness error, never a disagreement, with no answer-set diff kept; rulings
  can be scoped to one `(op, args)` case with `--adjudicate … -- <args>`, an
  op-level ruling is labelled as reused, rulings are never window-filtered,
  and a sink of nothing but failed pairs aborts loudly instead of printing a
  clean zero. `VV_SHADOW_SINK` overrides the sink (tests only; banner printed).

## [1.1.0] — 2026-08-27

The agent-ergonomics release: byte budgets, structured output, invocation
amortization, a safe removal verb, and archives that actually work.

### Fixed
- **Size labels were characters, not bytes** — `outline`/`patch` under-reported
  multibyte sections in BOTH engines (parity agreed on the same wrong number);
  now true UTF-8 byte counts, pinned by hand-computed Unicode vectors.

### Added
- `--version` (byte-identical across entries); terse one-line no-args usage;
  one-suggestion command typo hints; help cleanup.
- `search --files` (paths only) and a global `--limit N` on every enumerator
  with an honest `(K of M …)` trailer; `search` folds `--limit` into `--k`.
- `--jsonl`: JSON Lines from the enumerators, `search`, and `lint` (`{"v":1}`
  first record, per-command fields, explicit `"truncated"` flag), structured
  `{"kind","message","next","exit"}` errors on stderr; `lint --quick --check`
  exits 1 on findings for CI. Measured 1.05–2.5× the bytes of the terse
  default — which is why it is opt-in.
- `batch` (JSONL read-ops on stdin, one process — measured 5.2× vs separate
  invocations) and `changed --since <epoch|ISO>`.
- `unresolved`, `templates` (ambiguity-marked), `prepend` (after-frontmatter,
  CAS-guarded); `new --template` refuses ambiguous prefixes and duplicated
  exact stems instead of silently picking one.
- `trash NOTE`: journaled removal to `.trash/` with a dry-run blast-radius
  report and plan digest — replaces the v1.0 "no delete" non-goal.
- `--generate man|complete-bash|complete-zsh|complete-fish`, rendered from a
  declarative command table gate-pinned to the dispatcher in both directions.

### Distribution
- Release archives bundle BOTH engines (the v1.0 binary lost most of its
  surface outside a checkout); python-entry resolution knows the archive
  layout, `VV_PYTHON`/`VV_PY_ENTRY` override, missing engines are grep-stable
  errors, and a VERSION skew between engines warns once. Four platforms
  (macOS arm64/x86_64, Linux x86_64/arm64), each archive smoke-tested unpacked
  before it ships, with man page + completions included.

## [1.0.0] — 2026-08-27

First public release. `vv` reads, writes, and refactors an Obsidian vault
headlessly, optimized so that every output byte is a token an agent has to pay
for.

### Added

**Read** — `outline` (section map with sha8 anchors), `read` (one section, by id
or heading), `show` (budgeted read with a hard UTF-8 byte ceiling and a
continuation token), `head`, `resolve`, and `search` (ranked full-text where a
note *named* for the query outranks mere mentions; `dir/` terms confine to a
folder; a quoted arg is one phrase, and a zero-hit phrase whose words do
co-occur prints a retry hint instead of silence).

**Write** — `patch` (section replace, compare-and-swap on the section's sha8),
`append`, `appendsec`, `set`/`unset` (frontmatter flips that leave the body
untouched), `new` (from a vault template), `daily-append`.

**Refactor** — link-aware `rename` and `move`, journaled with hash-manifested
backups. Dry-run by default: prints every link that will be rewritten plus a
plan digest, and `--apply <digest>` refuses to execute a plan that drifted since
you reviewed it.

**Graph & query** — `backlinks`, `links`, `impact`, `orphans`, `deadends`,
`board`, `tags`, `props`.

**Health** — `lint` (broken links, table-pipe render breaks), `index`, `doctor`,
and `doctor --rollback`/`--discard` to resolve a pending journal.

### Architecture

- **Two implementations, one semantics.** A std-only Rust binary is the default
  entry and answers the read, graph, frontmatter/query, and common write
  commands natively in 3–26 ms; it execs the stdlib-only Python implementation —
  the semantic authority — for everything it does not handle and for any input
  it is unsure about. `python3 src/vv.py` is a fully supported entry.
- **Zero dependencies** in both implementations: no crates, no PyPI packages.
- **Per-entry caches** under `~/.cache/vv/index/`, never inside the vault, never
  shared between entries. The native `.vvidx` link cache carries an integrity
  footer so a record-aligned partial write is detectable rather than silently
  serving missing links.

### Safety

- Every read and write path — `rename`/`move` destinations included — resolves
  through a realpath check that refuses to leave the vault.
- Compare-and-swap on every writer, because Obsidian is a second writer whenever
  the app is open.
- Journaled refactors recoverable after a hard crash (`os._exit`-level), with
  rollback that classifies each file first and never clobbers another writer's
  bytes — including an edit made *after* the crash.
- CRLF/LF, BOM, and EOF-newline preserved byte-for-byte; non-UTF-8 files refused
  rather than mangled.

### Verified

- Link semantics probed against Obsidian's own `metadataCache` on a live vault
  rather than assumed, then pinned three ways: an expected-vector corpus
  independent of both engines, differential engine-parity suites, and an opt-in
  oracle test that diffs `vv backlinks` against the running app (clean across
  1,400+ sampled note comparisons).
- `./run_tests.sh` runs eighteen suites — over 500 checks — including six
  native-vs-python differential suites (~300 checks), seeded property/fuzz
  invariants, crash injection at every write index, and a read-only verification
  pass over a real corpus.

### Known limits

Setext headings are not sections; `.canvas` and plugin link formats are refused
rather than guessed; angle-bracket markdown links are not rewritten by `rename`.
The frontmatter reader is YAML-*shaped*, not YAML — no block scalars, nested
maps, or anchors.

[Unreleased]: https://github.com/jquezada19/vv-cli/compare/v1.1.0...HEAD
[1.1.0]: https://github.com/jquezada19/vv-cli/releases/tag/v1.1.0
[1.0.0]: https://github.com/jquezada19/vv-cli/releases/tag/v1.0.0
