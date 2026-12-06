// graph.rs — native backlinks/links/orphans/deadends/impact (agent A,
// docs/rust-rewrite-plan.md). Ported LINE-FOR-LINE from src/vv_impl.py:
// cmd_backlinks, cmd_links, cmd_orphans, cmd_deadends, bare_resolves,
// link_matches, basename_index, scan_links/link_targets_in/masked_lines.
//
// Contract: happy path only. On ANY doubt (name miss/ambiguity, non-UTF-8,
// io error, unsupported flag) return Outcome::Fallback; main() execs Python,
// which stays the sole author of error text and exit codes.
//
// `impact` shells to `git status --porcelain` in Python and mixes frontmatter
// + occurrence-count formatting; the win from porting it natively is small and
// the parity surface is not, so it is Fallback here — see report.
#![allow(dead_code)]
use crate::readpath::{self, Outcome};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

pub fn run(cmd: &str, args: &[String], vault: &Path) -> Outcome {
    let t0 = Instant::now();
    match cmd {
        "backlinks" if args.len() == 1 => cmd_backlinks(&args[0], vault, t0),
        "links" if args.len() == 1 => cmd_links(&args[0], vault, t0),
        "orphans" if args.len() <= 1 => {
            cmd_orphans(args.first().map(|s| s.as_str()).unwrap_or(""), vault, t0)
        }
        "deadends" if args.is_empty() => cmd_deadends(vault, t0),
        // impact: git subprocess + frontmatter formatting — deliberately Fallback.
        _ => Outcome::Fallback,
    }
}

// ---------------------------------------------------------------------------
// link lexer — single-pass byte-level classifier + zero-alloc fast path
// (shared by graph.rs, cache.rs, and main.rs::cmd_linkscan).
// All delimiters (` `, `` ` ``, `~`, `<!--`, `-->`, `[[`, `]]`, `](`, `)`)
// are 7-bit ASCII bytes (< 0x80), which never occur inside multi-byte UTF-8
// sequences, so byte-indexed masking with 0u8 preserves UTF-8 validity and
// matches the char-level CommonMark/Obsidian rules byte-for-byte.
// ---------------------------------------------------------------------------

fn find_bytes(hay: &[u8], start: usize, pat: &[u8]) -> Option<usize> {
    if hay.len() < pat.len() || start + pat.len() > hay.len() {
        return None;
    }
    let first = pat[0];
    let mut i = start;
    let last = hay.len() - pat.len();
    while i <= last {
        if hay[i] == first && &hay[i..i + pat.len()] == pat {
            return Some(i);
        }
        i += 1;
    }
    None
}

fn mask_inline_code_bytes(masked: &mut [u8]) {
    let len = masked.len();
    let mut ci = 0usize;
    while ci < len {
        if masked[ci] == b'`' {
            let mut n = 1usize;
            while ci + n < len && masked[ci + n] == b'`' {
                n += 1;
            }
            let mut j = ci + n;
            let mut close: Option<usize> = None;
            while j < len {
                if masked[j] == b'`' {
                    let mut m = 1usize;
                    while j + m < len && masked[j + m] == b'`' {
                        m += 1;
                    }
                    if m == n {
                        close = Some(j);
                        break;
                    }
                    j += m;
                } else {
                    j += 1;
                }
            }
            if let Some(c) = close {
                masked[ci..c + n].fill(0);
                ci = c + n;
                continue;
            }
            ci += n;
            continue;
        }
        ci += 1;
    }
}

fn mask_comments_bytes(masked: &mut [u8], pos: &mut usize, in_comment: &mut bool) {
    while let Some(s) = find_bytes(masked, *pos, b"<!--") {
        match find_bytes(masked, s + 4, b"-->") {
            Some(e) => {
                masked[s..e + 3].fill(0);
                *pos = e + 3;
            }
            None => {
                masked[s..].fill(0);
                *in_comment = true;
                break;
            }
        }
    }
}

fn extract_links_from_str(s: &str, line_no: usize, emit: &mut impl FnMut(usize, char, String)) {
    let b = s.as_bytes();
    let mut j = 0usize;
    while j + 1 < b.len() {
        if b[j] == b'[' && b[j + 1] == b'[' {
            if let Some(end) = find_bytes(b, j + 2, b"]]") {
                let inner = &s[j + 2..end];
                let seg = inner.split(['|', '#']).next().unwrap_or("").trim();
                let target = seg.strip_suffix('\\').map(str::trim_end).unwrap_or(seg);
                if !target.is_empty() && !target.as_bytes().contains(&0) {
                    emit(line_no, 'w', target.to_string());
                }
                j = end + 2;
                continue;
            }
        }
        if b[j] == b']' && b[j + 1] == b'(' && (j == 0 || b[j - 1] != b']') {
            if let Some(off) = b[j + 2..].iter().position(|&c| c == b')') {
                let end = j + 2 + off;
                let inner = &s[j + 2..end];
                if inner.ends_with(".md")
                    && !inner.contains(char::is_whitespace)
                    && !inner.as_bytes().contains(&0)
                {
                    emit(line_no, 'm', inner.to_string());
                }
                j = end + 1;
                continue;
            }
        }
        j += 1;
    }
}

fn for_each_active_link(text: &str, mut emit: impl FnMut(usize, char, String)) {
    // Frontmatter bounds (BOM tolerant), zero-alloc scan.
    let mut fm_end = 0usize;
    {
        let mut it = text.split('\n');
        if let Some(first) = it.next() {
            if first.trim_start_matches('\u{feff}').trim_end_matches('\r') == "---" {
                for (idx, l) in it.enumerate() {
                    if l.trim_end_matches('\r') == "---" {
                        fm_end = idx + 2;
                        break;
                    }
                }
            }
        }
    }
    let mut marker: Option<(u8, usize)> = None;
    let mut in_comment = false;
    let mut masked_buf: Vec<u8> = Vec::new();
    for (i, raw) in text.split('\n').enumerate() {
        let raw = raw.trim_end_matches('\r');
        let bytes = raw.as_bytes();
        if !in_comment {
            let indent = bytes.iter().take_while(|&&b| b == b' ').count();
            let trimmed = &raw[indent..];
            let tb = trimmed.as_bytes();
            let fence: Option<(u8, usize, &str)> = if indent <= 3
                && tb.len() >= 3
                && ((tb[0] == b'`' && tb[1] == b'`' && tb[2] == b'`')
                    || (tb[0] == b'~' && tb[1] == b'~' && tb[2] == b'~'))
            {
                let c = tb[0];
                let n = tb.iter().take_while(|&&x| x == c).count();
                Some((c, n, &trimmed[n..]))
            } else {
                None
            };
            let mut line_fenced = false;
            if i >= fm_end {
                match (marker, fence) {
                    (None, Some((c, n, rest))) if c == b'~' || !rest.as_bytes().contains(&b'`') => {
                        marker = Some((c, n));
                        line_fenced = true;
                    }
                    (None, Some(_)) => {}
                    (Some((mc, mn)), Some((c, n, rest)))
                        if c == mc && n >= mn && rest.trim().is_empty() =>
                    {
                        marker = None;
                        line_fenced = true;
                    }
                    (Some(_), _) => line_fenced = true,
                    _ => {}
                }
            }
            if line_fenced {
                continue;
            }
        }
        // Single-pass byte-level classifier for this line.
        let mut has_backtick = false;
        let mut has_lt = false;
        let mut has_link = false;
        let mut prev = 0u8;
        for &b in bytes {
            match b {
                b'`' => has_backtick = true,
                b'<' => has_lt = true,
                b'[' if prev == b'[' => has_link = true,
                b'(' if prev == b']' => has_link = true,
                _ => {}
            }
            prev = b;
        }
        if !in_comment {
            if !has_backtick && !has_lt {
                if has_link {
                    extract_links_from_str(raw, i + 1, &mut emit);
                }
                continue;
            }
            if !has_lt && !has_link {
                // Inline code cannot span lines and there are no comments or links.
                continue;
            }
        } else if !has_backtick && find_bytes(bytes, 0, b"-->").is_none() {
            // Whole line inside an open HTML comment, no backticks that could mask `-->`.
            continue;
        }
        masked_buf.clear();
        masked_buf.extend_from_slice(bytes);
        if has_backtick {
            mask_inline_code_bytes(&mut masked_buf);
        }
        if in_comment {
            match find_bytes(&masked_buf, 0, b"-->") {
                None => continue,
                Some(e) => {
                    masked_buf[..e + 3].fill(0);
                    in_comment = false;
                    let mut pos = e + 3;
                    mask_comments_bytes(&mut masked_buf, &mut pos, &mut in_comment);
                }
            }
        } else if has_lt {
            let mut pos = 0usize;
            mask_comments_bytes(&mut masked_buf, &mut pos, &mut in_comment);
        }
        if has_link {
            if let Ok(s) = std::str::from_utf8(&masked_buf) {
                extract_links_from_str(s, i + 1, &mut emit);
            }
        }
    }
}

/// Active [[wiki]] / ](path.md) link targets with 1-based line numbers.
/// Shared by `cmd_linkscan` in main.rs.
pub fn active_links_lines(text: &str) -> Vec<(usize, char, String)> {
    let mut result = Vec::new();
    for_each_active_link(text, |line_no, kind, target| {
        result.push((line_no, kind, target));
    });
    result
}

/// Active [[wiki]] / ](path.md) link targets in `text`: kind 'w' or 'm'.
/// Fenced blocks (own-marker close), inline code spans and HTML comments are
/// excluded, matching link_targets_in/masked_lines in vv_impl.py.
pub fn active_links(text: &str) -> Vec<(char, String)> {
    let mut result = Vec::new();
    for_each_active_link(text, |_line_no, kind, target| {
        result.push((kind, target));
    });
    result
}

// ---------------------------------------------------------------------------
// single-walk parallel open+fstat helper for cache-backed graph commands
// ---------------------------------------------------------------------------

fn walk_and_stat(vault: &Path) -> Option<(Vec<PathBuf>, HashMap<String, (u128, u64, u64)>)> {
    use std::os::unix::fs::MetadataExt;
    let t0 = Instant::now();
    let mut files = Vec::new();
    if !crate::walk_checked(vault, &mut files, false, false) {
        return None;
    }
    let stat_one = |p: &Path| -> Option<(String, (u128, u64, u64))> {
        let f = fs::File::open(p).ok()?;
        let md = f.metadata().ok()?;
        let mt = (md.mtime() as u128) * 1_000_000_000 + (md.mtime_nsec() as u128);
        let rp = rel_string(p, vault);
        Some((rp, (mt, md.len(), md.ino())))
    };
    let mut disk: HashMap<String, (u128, u64, u64)> = HashMap::with_capacity(files.len());
    if files.len() <= 8 {
        for p in &files {
            let (rp, st) = stat_one(p)?;
            disk.insert(rp, st);
        }
    } else {
        let nthreads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .min(8)
            .min(files.len())
            .max(1);
        let chunk = files.len().div_ceil(nthreads).max(1);
        let parts: Option<Vec<Vec<(String, (u128, u64, u64))>>> = std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(nthreads);
            for part in files.chunks(chunk) {
                handles.push(s.spawn(move || {
                    let mut local = Vec::with_capacity(part.len());
                    for p in part {
                        local.push(stat_one(p)?);
                    }
                    Some(local)
                }));
            }
            let mut all = Vec::with_capacity(nthreads);
            for h in handles {
                all.push(h.join().ok()??);
            }
            Some(all)
        });
        for part in parts? {
            for (rp, st) in part {
                disk.insert(rp, st);
            }
        }
    }
    crate::cache::prof("walk_and_stat", t0);
    Some((files, disk))
}

// ---------------------------------------------------------------------------
// path helpers — posix-lexical, no filesystem access (paths here are already
// absolute and constructed by walk_ex the same way vv_impl.py builds them).
// ---------------------------------------------------------------------------

fn rel_string(p: &Path, vault: &Path) -> String {
    p.strip_prefix(vault)
        .map(|r| r.to_string_lossy().to_string())
        .unwrap_or_else(|_| p.to_string_lossy().to_string())
}

fn basename_noext_lower(p: &Path) -> Option<String> {
    let name = p.file_name()?.to_str()?;
    Some(name.strip_suffix(".md").unwrap_or(name).to_lowercase())
}

fn contains_icase(haystack: &str, needle_lower: &str) -> bool {
    if haystack.is_ascii() && needle_lower.is_ascii() {
        let h = haystack.as_bytes();
        let n = needle_lower.as_bytes();
        if n.is_empty() {
            return true;
        }
        if n.len() > h.len() {
            return false;
        }
        let first = n[0];
        let first_upper = first.to_ascii_uppercase();
        for i in 0..=h.len() - n.len() {
            let b = h[i];
            if (b == first || b == first_upper)
                && h[i + 1..i + n.len()]
                    .iter()
                    .zip(&n[1..])
                    .all(|(a, b)| a.to_ascii_lowercase() == *b)
            {
                return true;
            }
        }
        false
    } else {
        haystack.to_lowercase().contains(needle_lower)
    }
}

fn posix_dirname(p: &str) -> String {
    match p.rfind('/') {
        Some(i) => p[..i].to_string(),
        None => String::new(),
    }
}

fn posix_join(a: &str, b: &str) -> String {
    if b.starts_with('/') {
        return b.to_string();
    }
    if a.is_empty() {
        return b.to_string();
    }
    if a.ends_with('/') {
        format!("{}{}", a, b)
    } else {
        format!("{}/{}", a, b)
    }
}

/// os.path.normpath, POSIX case, lexical only (no symlink resolution).
fn posix_normpath(p: &str) -> String {
    let is_abs = p.starts_with('/');
    let mut parts: Vec<&str> = Vec::new();
    for comp in p.split('/') {
        match comp {
            "" | "." => continue,
            ".." => {
                if let Some(&last) = parts.last() {
                    if last != ".." {
                        parts.pop();
                    } else {
                        parts.push("..");
                    }
                } else if !is_abs {
                    parts.push("..");
                }
            }
            c => parts.push(c),
        }
    }
    let joined = parts.join("/");
    if is_abs {
        format!("/{}", joined)
    } else if joined.is_empty() {
        ".".to_string()
    } else {
        joined
    }
}

/// urllib.parse.unquote (utf-8, errors='replace' approximated with lossy).
fn unquote(s: &str) -> String {
    fn hexval(b: u8) -> Option<u8> {
        match b {
            b'0'..=b'9' => Some(b - b'0'),
            b'a'..=b'f' => Some(b - b'a' + 10),
            b'A'..=b'F' => Some(b - b'A' + 10),
            _ => None,
        }
    }
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(h), Some(l)) = (hexval(bytes[i + 1]), hexval(bytes[i + 2])) {
                out.push((h << 4) | l);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ---------------------------------------------------------------------------
// winner rules — vv_impl.py:610-650, ported exactly.
// ---------------------------------------------------------------------------

fn basename_index(files: &[PathBuf]) -> HashMap<String, Vec<PathBuf>> {
    let mut idx: HashMap<String, Vec<PathBuf>> = HashMap::new();
    for p in files {
        if let Some(b) = basename_noext_lower(p) {
            idx.entry(b).or_default().push(p.clone());
        }
    }
    idx
}

fn bare_resolves_cands(from_fp: &Path, tgt_fp: &Path, cands: &[&PathBuf], vault: &Path) -> bool {
    if cands.len() <= 1 {
        return true;
    }
    let from_dir = from_fp.parent();
    let same_dir: Vec<&PathBuf> = cands
        .iter()
        .copied()
        .filter(|c| c.parent() == from_dir)
        .collect();
    let pool: &[&PathBuf] = if !same_dir.is_empty() {
        &same_dir
    } else {
        cands
    };
    let winner = pool
        .iter()
        .min_by_key(|p| {
            let r = rel_string(p, vault);
            (r.chars().count(), r)
        })
        .unwrap();
    **winner == *tgt_fp
}

fn bare_resolves(
    from_fp: &Path,
    tgt_fp: &Path,
    idx: &HashMap<String, Vec<PathBuf>>,
    vault: &Path,
) -> bool {
    let base = match basename_noext_lower(tgt_fp) {
        Some(b) => b,
        None => return true,
    };
    let cands = match idx.get(&base) {
        Some(c) => c,
        None => return true,
    };
    if cands.len() <= 1 {
        return true;
    }
    let refs: Vec<&PathBuf> = cands.iter().collect();
    bare_resolves_cands(from_fp, tgt_fp, &refs, vault)
}

fn link_matches_cands(
    from_fp: &Path,
    kind: char,
    target: &str,
    tgt_fp: &Path,
    tgt_base: &str,
    tgt_rel_noext: &str,
    tgt_cands: &[&PathBuf],
    vault: &Path,
) -> bool {
    if kind == 'w' {
        let t = target.trim().to_lowercase();
        let t_noext = t.strip_suffix(".md").unwrap_or(&t);
        if t_noext == tgt_base {
            return bare_resolves_cands(from_fp, tgt_fp, tgt_cands, vault);
        }
        return t_noext == tgt_rel_noext;
    }
    let dec = unquote(target.trim());
    let from_dir = posix_dirname(&from_fp.to_string_lossy());
    let cand = posix_normpath(&posix_join(&from_dir, &dec));
    let tgt_str = tgt_fp.to_string_lossy().to_string();
    if cand == tgt_str {
        return true;
    }
    let cand2 = posix_normpath(&posix_join(&vault.to_string_lossy(), &dec));
    cand2 == tgt_str
}

// ---------------------------------------------------------------------------
// commands
// ---------------------------------------------------------------------------

fn cmd_backlinks(ref_: &str, vault: &Path, t0: Instant) -> Outcome {
    let fp = match readpath::resolve(vault, ref_, "backlinks") {
        Ok(f) => f,
        Err(o) => return o,
    };
    // A typed path that is not in normal form (`./Hub`, `Area/../Hub`) names
    // the note, but python then compares it as a STRING against walked paths
    // and gets a different list (the note's own links count): python's.
    if crate::normpath(&fp).as_os_str() != fp.as_os_str() {
        return Outcome::Fallback;
    }
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let tgt_base = match basename_noext_lower(&fp) {
        Some(b) => b,
        None => return Outcome::Fallback,
    };
    let tgt_rel = rel_string(&fp, vault);
    let tgt_rel_noext = tgt_rel
        .strip_suffix(".md")
        .unwrap_or(&tgt_rel)
        .to_lowercase();

    let Some((files, disk)) = walk_and_stat(vault) else {
        return Outcome::Fallback; // incomplete walk: python warns (read) or refuses (write)
    };
    // Collect only notes sharing tgt_base instead of building a full basename_index.
    let tgt_cands: Vec<&PathBuf> = files
        .iter()
        .filter(|p| basename_noext_lower(p).as_deref() == Some(tgt_base.as_str()))
        .collect();

    let mut hits: HashSet<String> = HashSet::new();
    if let Some(cachemap) = crate::cache::links_map_with_disk(vault, &disk) {
        for (rp, fl) in &cachemap {
            let mut joined: Option<PathBuf> = None;
            for (kind, target) in &fl.links {
                if *kind == 'w' && !contains_icase(target, &tgt_base) {
                    continue;
                }
                let p = joined.get_or_insert_with(|| vault.join(rp));
                if *p == fp {
                    break; // non-UTF-8 rows are lexed lossily, like python's scan_links
                }
                if link_matches_cands(
                    p,
                    *kind,
                    target,
                    &fp,
                    &tgt_base,
                    &tgt_rel_noext,
                    &tgt_cands,
                    vault,
                ) {
                    hits.insert(rp.clone());
                    break;
                }
            }
        }
    } else {
        // cache doubtful: parallel live scan, never a wrong answer
        let nthreads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .min(8)
            .min(files.len())
            .max(1);
        let chunk = files.len().div_ceil(nthreads).max(1);
        let found: Option<Vec<String>> = std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(nthreads);
            let fp_ref = &fp;
            let tgt_base_ref = tgt_base.as_str();
            let tgt_rel_noext_ref = tgt_rel_noext.as_str();
            let tgt_cands_ref = &tgt_cands;
            for part in files.chunks(chunk) {
                handles.push(s.spawn(move || {
                    let mut local = Vec::new();
                    for p in part {
                        if p == fp_ref {
                            continue;
                        }
                        let Some(text) = crate::read_lossy(p) else {
                            continue;
                        };
                        for (kind, target) in active_links(&text) {
                            if kind == 'w' && !contains_icase(&target, tgt_base_ref) {
                                continue;
                            }
                            if link_matches_cands(
                                p,
                                kind,
                                &target,
                                fp_ref,
                                tgt_base_ref,
                                tgt_rel_noext_ref,
                                tgt_cands_ref,
                                vault,
                            ) {
                                local.push(rel_string(p, vault));
                                break;
                            }
                        }
                    }
                    local
                }));
            }
            let mut all = Vec::new();
            for h in handles {
                all.extend(h.join().ok()?);
            }
            Some(all)
        });
        let Some(found) = found else {
            return Outcome::Fallback;
        };
        hits.extend(found);
    }
    let mut sorted: Vec<String> = hits.into_iter().collect();
    sorted.sort();
    let mut buf = String::new();
    readpath::push_limited(&mut buf, &sorted, sorted.len(), "backlinks");
    let n = readpath::emit(&buf);
    readpath::log_metrics("backlinks", t0, n, cf, None);
    Outcome::Done(0)
}

fn cmd_links(ref_: &str, vault: &Path, t0: Instant) -> Outcome {
    let fp = match readpath::resolve(vault, ref_, "links") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    // cmd_links calls read_raw(fp) directly (no try/except) — non-UTF-8
    // there is a real python error (exit 5), so Fallback rather than skip.
    let text = match fs::read_to_string(&fp) {
        Ok(t) => t,
        Err(_) => return Outcome::Fallback,
    };
    let mut seen: Vec<String> = Vec::new();
    for (kind, target) in active_links(&text) {
        if kind == 'w' && !seen.contains(&target) {
            seen.push(target);
        }
    }
    let mut buf = String::new();
    readpath::push_limited(&mut buf, &seen, seen.len(), "links");
    let n = readpath::emit(&buf);
    readpath::log_metrics("links", t0, n, cf, None);
    Outcome::Done(0)
}

fn cmd_orphans(folder: &str, vault: &Path, t0: Instant) -> Outcome {
    let root: PathBuf = if folder.is_empty() {
        vault.to_path_buf()
    } else {
        // Resolve like python's _scope: canonicalize, strip the canonical vault,
        // re-join onto `vault` so the prefix matches walk_ex's own paths.
        // canonicalize is realpath(3), which on Darwin answers the STORED
        // spelling of every component (case and unicode normalization) —
        // observed, not a documented contract; the read-out suite's native
        // RI2ci/RI2nf pin it. python's realpath does not, so its _scope
        // respells the rel itself. An
        // in-vault symlinked folder used to answer a silent 0 natively while
        // python answered correctly. A missing folder is
        // python's `not-found` to print.
        let joined = match readpath::contain(vault, folder) {
            Some(p) => p,
            None => return Outcome::Fallback,
        };
        if !joined.is_dir() {
            // a FILE scope: python refuses it by name (a file as a sync scope
            // used to retire that file's own index row) — parity with board/props
            return Outcome::Fallback;
        }
        // Resolve first, then test every component of the RESOLVED rel against
        // the skip list — python refuses a skip dir at any depth, reached by
        // any spelling (`Sub/../graphify-out`, a symlink named otherwise), and
        // that refusal is python's to print. readpath::contain is the one
        // containment RULE; orphans additionally re-joins the canonical rel
        // onto `vault` because it prefix-compares against walk_ex's paths.
        // yagni: needed for parity, not defence — walk_ex prunes skip dirs by
        // child name, so the root itself would be walked; drop only if walk_ex
        // ever rejects a skip-dir root.
        match (fs::canonicalize(&joined), fs::canonicalize(vault)) {
            (Ok(real), Ok(vreal)) => match real.strip_prefix(&vreal) {
                Ok(rel) => {
                    let skipped = rel.components().any(|c| match c {
                        std::path::Component::Normal(n) => {
                            let n = n.to_string_lossy();
                            n.starts_with('.') || crate::SKIP_DIRS.contains(&n.as_ref())
                        }
                        _ => false,
                    });
                    if skipped {
                        return Outcome::Fallback;
                    }
                    // an empty rel is the root itself: never vault.join("") (a
                    // trailing separator that no walked path shares)
                    if rel.as_os_str().is_empty() {
                        vault.to_path_buf()
                    } else {
                        vault.join(rel)
                    }
                }
                Err(_) => return Outcome::Fallback,
            },
            _ => return Outcome::Fallback,
        }
    };
    let Some((files, disk)) = walk_and_stat(vault) else {
        return Outcome::Fallback; // incomplete walk: python warns (read) or refuses (write)
    };
    let idx = basename_index(&files);

    let mut path_targets: HashSet<String> = HashSet::new();
    let mut bare_by_name: HashMap<String, Vec<PathBuf>> = HashMap::new();
    let mut record = |p: &Path, rp: &str, file_links: &[(char, String)]| {
        for (kind, target) in file_links {
            let tl = target.trim().to_lowercase();
            if *kind == 'm' {
                let dec = unquote(&tl);
                let dec = dec.strip_suffix(".md").unwrap_or(&dec);
                let dirn = posix_dirname(rp);
                path_targets.insert(posix_normpath(&posix_join(&dirn, dec)).to_lowercase());
                path_targets.insert(posix_normpath(dec).to_lowercase());
                continue;
            }
            let tl2 = tl.strip_suffix(".md").unwrap_or(&tl);
            if tl2.contains('/') {
                path_targets.insert(tl2.to_string());
            } else {
                bare_by_name
                    .entry(tl2.to_string())
                    .or_default()
                    .push(p.to_path_buf());
            }
        }
    };

    if let Some(cm) = crate::cache::links_map_with_disk(vault, &disk) {
        for (rp, fl) in &cm {
            let p = vault.join(rp);
            record(&p, rp, &fl.links);
        }
    } else {
        let nthreads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .min(8)
            .min(files.len())
            .max(1);
        let chunk = files.len().div_ceil(nthreads).max(1);
        let live: Option<Vec<(PathBuf, String, Vec<(char, String)>)>> = std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(nthreads);
            for part in files.chunks(chunk) {
                handles.push(s.spawn(move || {
                    let mut local = Vec::with_capacity(part.len());
                    for p in part {
                        if let Some(text) = crate::read_lossy(p) {
                            local.push((p.clone(), rel_string(p, vault), active_links(&text)));
                        }
                    }
                    local
                }));
            }
            let mut all = Vec::new();
            for h in handles {
                all.extend(h.join().ok()?);
            }
            Some(all)
        });
        let Some(live) = live else {
            return Outcome::Fallback;
        };
        for (p, rp, file_links) in &live {
            record(p, rp, file_links);
        }
    }

    let mut sorted_files: Vec<(String, PathBuf)> = files
        .iter()
        .map(|p| (p.to_string_lossy().to_string(), p.clone()))
        .collect();
    sorted_files.sort_by(|a, b| a.0.cmp(&b.0));
    let root_str = root.to_string_lossy().to_string();
    let root_prefix = format!("{}/", root_str);

    let mut buf = String::new();
    let mut entries: Vec<String> = Vec::new();
    for (pstr, p) in &sorted_files {
        let included = pstr == &root_str || pstr.starts_with(&root_prefix) || folder.is_empty();
        if !included {
            continue;
        }
        let base = match basename_noext_lower(p) {
            Some(b) => b,
            None => continue,
        };
        let rp = rel_string(p, vault);
        let rel_noext = rp.strip_suffix(".md").unwrap_or(&rp).to_lowercase();
        let linked = path_targets.contains(&rel_noext)
            || bare_by_name.get(&base).is_some_and(|srcs| {
                srcs.iter()
                    .any(|src| src != p && bare_resolves(src, p, &idx, vault))
            });
        if !linked {
            entries.push(rp);
        }
    }
    readpath::push_limited(&mut buf, &entries, entries.len(), "orphans");
    let bytes = readpath::emit(&buf);
    readpath::log_metrics("orphans", t0, bytes, 0, None);
    Outcome::Done(0)
}

fn cmd_deadends(vault: &Path, t0: Instant) -> Outcome {
    let Some((files, disk)) = walk_and_stat(vault) else {
        return Outcome::Fallback; // incomplete walk: python warns (read) or refuses (write)
    };
    let mut rels: Vec<String> = files.iter().map(|p| rel_string(p, vault)).collect();
    rels.sort();

    let cachemap = crate::cache::links_map_with_disk(vault, &disk);
    let mut buf = String::new();
    let entries: Vec<String> = if let Some(cm) = &cachemap {
        let mut out = Vec::new();
        for rp in &rels {
            match cm.get(rp) {
                Some(fl) => {
                    if fl.links.is_empty() {
                        out.push(rp.clone());
                    }
                }
                None => return Outcome::Fallback, // cache/walk disagree: refuse to guess
            }
        }
        out
    } else if rels.is_empty() {
        Vec::new()
    } else {
        let nthreads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .min(8)
            .min(rels.len())
            .max(1);
        let chunk = rels.len().div_ceil(nthreads).max(1);
        let parts: Option<Vec<Vec<String>>> = std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(nthreads);
            for part in rels.chunks(chunk) {
                handles.push(s.spawn(move || {
                    let mut local = Vec::new();
                    for rp in part {
                        let bytes = fs::read(vault.join(rp)).ok()?;
                        if active_links(&String::from_utf8_lossy(&bytes)).is_empty() {
                            local.push(rp.clone());
                        }
                    }
                    Some(local)
                }));
            }
            let mut all = Vec::with_capacity(nthreads);
            for h in handles {
                all.push(h.join().ok()??);
            }
            Some(all)
        });
        let Some(parts) = parts else {
            return Outcome::Fallback;
        };
        parts.into_iter().flatten().collect()
    };
    readpath::push_limited(&mut buf, &entries, entries.len(), "deadends");
    let bytes = readpath::emit(&buf);
    readpath::log_metrics("deadends", t0, bytes, 0, None);
    Outcome::Done(0)
}
