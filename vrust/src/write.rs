// write.rs — native write commands (set, unset, append, appendsec, prepend,
// daily-append, new, patch). Ported from src/vv_impl.py: yaml_scalar
// (+ _YAML_LEAD, _is_wellformed_quoted, _is_balanced_flow), split_fm_full,
// block_scalar_key, file_sig, atomic_write, splice, and the _dirty_gate
// journal check. Refusals for these commands are worded natively via err.rs.
//
// D9 (CAS conflict stale refusal) still hands off to python; `new --template`
// hands off on glob metacharacters, leading `.`, `/`, or symlinked template
// directories.
#![allow(dead_code)]
use crate::readpath::{self, Outcome};
use std::fs;
use std::io::Write;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

const BOM: char = '\u{feff}';

// ---------- _dirty_gate (pending-journal CAS) ----------

fn journal_root() -> PathBuf {
    if let Some(v) = std::env::var_os("VV_JOURNAL_ROOT") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    let home = std::env::var("HOME").unwrap_or_default();
    Path::new(&home).join(".cache/vv/journals")
}

fn vault_journal_root(vault: &Path) -> PathBuf {
    // python keys the journal on `os.path.realpath(VAULT)`, which keeps the
    // typed spelling of a name the filesystem folds
    let real = readpath::realpath_of(vault);
    let vid = &readpath::sha256_hex(real.to_string_lossy().as_bytes())[..12];
    journal_root().join(vid)
}

/// Mirror of `_dirty_gate` / `_pending_journals` in src/vv_impl.py: ignore
/// dotfiles (like `glob.glob("*")`), sort lexicographically, and emit the
/// canonical exit-4 refusal natively when a pending journal exists.
fn check_dirty_gate(vault: &Path, op: &str) -> Result<(), Outcome> {
    let root = vault_journal_root(vault);
    let rd = match fs::read_dir(&root) {
        Ok(it) => it,
        Err(_) => return Ok(()),
    };
    let mut names: Vec<String> = Vec::new();
    for entry in rd.flatten() {
        let os = entry.file_name();
        let Some(s) = os.to_str() else {
            return Err(Outcome::Fallback);
        };
        if !s.starts_with('.') {
            names.push(s.to_string());
        }
    }
    if names.is_empty() {
        return Ok(());
    }
    names.sort();
    Err(crate::err::die(
        op,
        &format!(
            "dirty: pending journal {} — resolve with vv doctor (rollback or discard) before writing",
            names[0]
        ),
        None,
        4,
    ))
}

// ---------- file_sig / atomic_write / read_raw ----------

type Sig = (i64, u64);

fn file_sig(fp: &Path) -> Option<Sig> {
    let md = fs::metadata(fp).ok()?;
    let ns = (md.mtime() as i64) * 1_000_000_000 + md.mtime_nsec() as i64;
    Some((ns, md.len()))
}

fn elem_cr(lines: &[&str], i: usize) -> bool {
    // the final element is unterminated by construction, so it never counts
    i + 1 < lines.len() && lines[i].ends_with('\r')
}

fn insert_cr(lines: &[&str], at: usize) -> bool {
    // nearest terminated line above the insertion point, else below, else LF
    let last_term = lines.len().saturating_sub(1);
    let above = at.min(last_term);
    if above > 0 {
        return lines[above - 1].ends_with('\r');
    }
    if at < last_term {
        return lines[at].ends_with('\r');
    }
    false
}

fn last_eol(text: &str) -> &'static str {
    match text.rfind('\n') {
        Some(i) if i > 0 && text.as_bytes()[i - 1] == b'\r' => "\r\n",
        _ => "\n",
    }
}

struct FmParts {
    bom: String,
    eol1: String,
    fm_lines: Vec<String>,
    eol2: String,
    tail: String,
    body: String,
}

fn fm_parts(text: &str) -> Option<FmParts> {
    // checked FIRST: split_fm_full would run on to a later `---` in the body
    if let Some(p) = empty_fm_parts(text) {
        return Some(p);
    }
    let (fm, body, tail, bom) = split_fm_full(text);
    let fm = fm?;
    let head = &text[..text.len() - body.len()];
    let after_open = &head[bom.len() + 3..];
    let eol1 = if after_open.starts_with("\r\n") {
        "\r\n"
    } else {
        "\n"
    };
    let rest = &after_open[eol1.len() + fm.len()..];
    let eol2 = &rest[..rest.len() - 3 - tail.len()];
    Some(FmParts {
        bom,
        eol1: eol1.to_string(),
        fm_lines: fm.split('\n').map(|s| s.to_string()).collect(),
        eol2: eol2.to_string(),
        tail,
        body,
    })
}

/// An EMPTY block (`---` directly followed by an exact `---` line) is
/// frontmatter with no lines: `fm_lines` is empty and `eol2` is "", so
/// `fm_join` still reproduces the text and a writer inserts into the block
/// instead of stacking a second one on top of it (mirrors `_fm_parts`).
fn empty_fm_parts(text: &str) -> Option<FmParts> {
    let bom = if text.starts_with(BOM) {
        BOM.to_string()
    } else {
        String::new()
    };
    let t = &text[bom.len()..];
    let (eol1, rest) = if let Some(r) = t.strip_prefix("---\r\n") {
        ("\r\n", r)
    } else {
        ("\n", t.strip_prefix("---\n")?)
    };
    let post = rest.strip_prefix("---")?;
    let (tail, body) = if let Some(b) = post.strip_prefix("\r\n") {
        ("\r\n", b)
    } else if let Some(b) = post.strip_prefix('\n') {
        ("\n", b)
    } else if post.is_empty() {
        ("", post)
    } else {
        return None;
    };
    Some(FmParts {
        bom,
        eol1: eol1.to_string(),
        fm_lines: Vec::new(),
        eol2: String::new(),
        tail: tail.to_string(),
        body: body.to_string(),
    })
}

fn fm_join(p: &FmParts) -> String {
    format!(
        "{}---{}{}{}---{}{}",
        p.bom,
        p.eol1,
        p.fm_lines.join("\n"),
        p.eol2,
        p.tail,
        p.body
    )
}

/// Atomic write with optional CAS on the pre-read signature. When `allow_create`
/// is true, creates a new file (following a dangling symlink via `realpath_of`).
/// Returns false on ANY doubt (CAS mismatch, io error) — caller must Fallback.
fn atomic_write_opts(
    fp: &Path,
    content: &str,
    expect_sig: Option<Sig>,
    allow_create: bool,
) -> bool {
    let target: PathBuf = match fs::symlink_metadata(fp) {
        Ok(m) if m.file_type().is_symlink() => {
            if allow_create {
                readpath::realpath_of(fp)
            } else {
                match fs::canonicalize(fp) {
                    Ok(p) => p,
                    Err(_) => return false,
                }
            }
        }
        Ok(_) => fp.to_path_buf(),
        Err(_) if allow_create => fp.to_path_buf(),
        Err(_) => return false,
    };
    if let Some(sig) = expect_sig {
        if file_sig(&target) != Some(sig) {
            return false;
        }
    }
    let dir = target.parent().unwrap_or_else(|| Path::new("."));
    let pid = std::process::id();
    let mut tmp;
    let mut attempt: u32 = 0;
    let mut f = loop {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        tmp = dir.join(format!(".vv-{}-{}-{}.tmp", pid, nanos, attempt));
        match fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)
        {
            Ok(f) => break f,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                attempt += 1;
                if attempt > 1000 {
                    return false;
                }
                continue;
            }
            Err(_) => return false,
        }
    };
    if f.write_all(content.as_bytes()).is_err() {
        drop(f);
        let _ = fs::remove_file(&tmp);
        return false;
    }
    if f.flush().is_err() {
        drop(f);
        let _ = fs::remove_file(&tmp);
        return false;
    }
    drop(f);
    if fs::rename(&tmp, &target).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    true
}

fn atomic_write(fp: &Path, content: &str, expect_sig: Option<Sig>) -> bool {
    atomic_write_opts(fp, content, expect_sig, false)
}

// ---------- split_fm_full (fm, body, tail, bom) ----------

fn split_fm_full(text: &str) -> (Option<String>, String, String, String) {
    let bom = if text.starts_with(BOM) {
        BOM.to_string()
    } else {
        String::new()
    };
    let t = &text[bom.len()..];
    let rest = if let Some(r) = t.strip_prefix("---\r\n") {
        r
    } else if let Some(r) = t.strip_prefix("---\n") {
        r
    } else {
        return (None, text.to_string(), String::new(), bom);
    };
    let bytes = rest.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\n' {
            let mut fm_end = i;
            if fm_end > 0 && bytes[fm_end - 1] == b'\r' {
                fm_end -= 1;
            }
            let after = &rest[i + 1..];
            if let Some(post) = after.strip_prefix("---") {
                let (tail, body) = if let Some(b) = post.strip_prefix("\r\n") {
                    ("\r\n", b)
                } else if let Some(b) = post.strip_prefix('\n') {
                    ("\n", b)
                } else {
                    ("", post)
                };
                return (
                    Some(rest[..fm_end].to_string()),
                    body.to_string(),
                    tail.to_string(),
                    bom,
                );
            }
        }
        i += 1;
    }
    (None, text.to_string(), String::new(), bom)
}

// ---------- block_scalar_key ----------

fn block_scalar_key(fm_lines: &[String], key: &str) -> bool {
    for (i, l) in fm_lines.iter().enumerate() {
        if let Some(rest) = l.strip_prefix(key) {
            if let Some(rest2) = rest.strip_prefix(':') {
                let val = rest2.trim_matches(crate::err::py_space);
                let is_block_form = matches!(val, ">" | "|" | ">-" | "|-" | ">+" | "|+" | "");
                if is_block_form {
                    let nxt = fm_lines.get(i + 1).map(|s| s.as_str()).unwrap_or("");
                    let nxt_first = nxt.chars().next();
                    let indented = matches!(nxt_first, Some(' ') | Some('\t'));
                    let block_marker =
                        !val.is_empty() && (val.starts_with('|') || val.starts_with('>'));
                    if indented || block_marker {
                        return true;
                    }
                }
                return false;
            }
        }
    }
    false
}

// ---------- yaml_scalar ----------

const YAML_LEAD: &str = "[]{}#&*!|>'\"%@`,";

fn is_wellformed_quoted(v: &str) -> bool {
    let chars: Vec<char> = v.chars().collect();
    if chars.len() < 2 {
        return false;
    }
    let first = chars[0];
    let last = chars[chars.len() - 1];
    if first != last || (first != '"' && first != '\'') {
        return false;
    }
    let inner = &chars[1..chars.len() - 1];
    if first == '\'' {
        return inner.iter().filter(|&&c| c == '\'').count() % 2 == 0;
    }
    let mut i = 0usize;
    while i < inner.len() {
        if inner[i] == '\\' {
            i += 2;
            continue;
        }
        if inner[i] == '"' {
            return false;
        }
        i += 1;
    }
    true
}

fn is_balanced_flow(v: &str) -> bool {
    let first = match v.chars().next() {
        Some(c) => c,
        None => return false,
    };
    if first != '[' && first != '{' {
        return false;
    }
    let mut stack: Vec<char> = Vec::new();
    for ch in v.chars() {
        match ch {
            '[' | '{' => stack.push(ch),
            ']' => {
                if stack.pop() != Some('[') {
                    return false;
                }
            }
            '}' if stack.pop() != Some('{') => {
                return false;
            }
            _ => {}
        }
    }
    stack.is_empty()
}

fn indicator_before_space(v: &str) -> bool {
    let mut it = v.chars();
    match it.next() {
        Some(c) if c == '-' || c == '?' || c == ':' => match it.next() {
            None => true,
            Some(c2) => c2.is_whitespace(),
        },
        _ => false,
    }
}

fn yaml_scalar(v: &str) -> String {
    if v.is_empty() {
        return "\"\"".to_string();
    }
    if is_wellformed_quoted(v) || is_balanced_flow(v) {
        return v.to_string();
    }
    let first = v.chars().next().unwrap();
    let needs = v.contains(": ")
        || v.ends_with(':')
        || v.contains(" #")
        || YAML_LEAD.contains(first)
        || v != v.trim()
        || indicator_before_space(v)
        || v.contains('\n')
        || v.contains('\r')
        || v.contains('\t')
        || v.chars().any(|c| (c as u32) < 0x20);
    if !needs {
        return v.to_string();
    }
    let mut esc = String::with_capacity(v.len() + 2);
    for c in v.chars() {
        match c {
            '\\' => esc.push_str("\\\\"),
            '"' => esc.push_str("\\\""),
            '\n' => esc.push_str("\\n"),
            '\r' => esc.push_str("\\r"),
            '\t' => esc.push_str("\\t"),
            _ => esc.push(c),
        }
    }
    format!("\"{}\"", esc)
}

// ---------- splice (used by appendsec; patch would reuse it too) ----------

fn splice(lines: &[&str], start: usize, end: usize, new_lines: &[String]) -> String {
    let ended_with_newline = !lines.is_empty() && lines.last().unwrap().is_empty();
    let end_c = end.min(lines.len());
    let old: Vec<&str> = lines[start..end_c].to_vec();
    let mut body: Vec<String> = new_lines
        .iter()
        .map(|b| b.trim_end_matches('\r').to_string())
        .collect();
    if end >= lines.len() {
        if ended_with_newline {
            if body.is_empty() || body.last().map(|s| s.as_str()) != Some("") {
                body.push(String::new());
            }
        } else if body.last().map(|s| s.as_str()) == Some("") {
            body.pop();
        }
    }
    let old_c: Vec<&str> = old.iter().map(|o| o.trim_end_matches('\r')).collect();
    let mut p = 0;
    while p < old_c.len() && p < body.len() && old_c[p] == body[p] {
        p += 1;
    }
    let mut s = 0;
    while s < old_c.len() - p
        && s < body.len() - p
        && old_c[old_c.len() - 1 - s] == body[body.len() - 1 - s]
    {
        s += 1;
    }
    let first = start + p;
    let cr = if p < old_c.len() - s && first + 1 < lines.len() {
        elem_cr(lines, first)
    } else {
        insert_cr(lines, first)
    };
    let middle: Vec<String> = body[p..body.len() - s]
        .iter()
        .map(|m| if cr { format!("{}\r", m) } else { m.clone() })
        .collect();
    let mut merged: Vec<String> = Vec::with_capacity(lines.len() + body.len());
    merged.extend(lines[..start].iter().map(|x| x.to_string()));
    merged.extend(old[..p].iter().map(|x| x.to_string()));
    let middle_empty = middle.is_empty();
    merged.extend(middle);
    let tail_empty = s == 0;
    merged.extend(old[old.len() - s..].iter().map(|x| x.to_string()));
    merged.extend(lines[end_c..].iter().map(|x| x.to_string()));
    if !middle_empty
        && first == lines.len()
        && !lines.is_empty()
        && !lines[lines.len() - 1].is_empty()
        && !merged[first - 1].ends_with('\r')
        && insert_cr(lines, lines.len() - 1)
    {
        merged[first - 1].push('\r'); // the old unterminated final line is no longer last
    }
    // The span reaches an unterminated EOF and no original tail is kept: the final element
    // is a middle line (its \r was added above) or a kept line that was terminated in the
    // original (its \r was that terminator), and it is unterminated now. When nothing
    // changed it is the original final line and its \r is content.
    if end >= lines.len() && !ended_with_newline && tail_empty && (!middle_empty || p < old.len()) {
        if let Some(last) = merged.last_mut() {
            if last.ends_with('\r') {
                last.pop();
            }
        }
    }
    merged.join("\n")
}

// ---------- helpers shared by the commands ----------

fn rel_of(vault: &Path, fp: &Path) -> String {
    readpath::rel_shown(vault, fp)
}

// ---------- commands ----------

fn cmd_set(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 3 {
        return Outcome::Fallback;
    }
    let (ref_, key, raw_value) = (&args[0], &args[1], &args[2]);
    if !crate::err::fm_key_ok(key) {
        // Before resolve or the journal gate: a usage error is about the
        // command line, not the vault (mirrors cmd_set in src/vv_impl.py).
        return crate::err::die(
            "set",
            &format!(
                "usage: set KEY must be a bare frontmatter key, got {} (KEY and VALUE are separate arguments; one key per call)",
                crate::err::q(key, "KEY")
            ),
            Some("vv set --help"),
            1,
        );
    }
    if let Err(o) = check_dirty_gate(vault, "set") {
        return o;
    }
    let t0 = std::time::Instant::now();
    let value = yaml_scalar(raw_value);
    let fp = match readpath::resolve(vault, ref_, "set") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let text = match readpath::read_raw(vault, &fp, "set") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let new_content = match fm_parts(&text) {
        None => {
            let (_, _, _, bom) = split_fm_full(&text);
            let rest = &text[bom.len()..];
            let first = rest.split('\n').next().unwrap_or("");
            let eol = if first.ends_with('\r') && rest.contains('\n') {
                "\r\n"
            } else {
                "\n"
            };
            format!(
                "{}---{}{}: {}{}---{}{}",
                bom, eol, key, value, eol, eol, rest
            )
        }
        Some(mut p) => {
            let stripped: Vec<String> = p
                .fm_lines
                .iter()
                .map(|l| l.trim_end_matches('\r').to_string())
                .collect();
            if block_scalar_key(&stripped, key) {
                return crate::err::die(
                    "set",
                    &format!("refused: '{}' has a multi-line/block value", key),
                    Some("edit the note directly (set would orphan continuation lines)"),
                    1,
                );
            }
            let prefix = format!("{}:", key);
            match p.fm_lines.iter().position(|l| l.starts_with(&prefix)) {
                Some(i) => {
                    let cr = if p.fm_lines[i].ends_with('\r') {
                        "\r"
                    } else {
                        ""
                    };
                    p.fm_lines[i] = format!("{}: {}{}", key, value, cr);
                }
                None => {
                    match p.fm_lines.last_mut() {
                        Some(last) => {
                            if p.eol2 == "\r\n" {
                                last.push('\r');
                            }
                        }
                        // empty block: the block takes the opener's terminator
                        None => p.eol2 = p.eol1.clone(),
                    }
                    p.fm_lines.push(format!("{}: {}", key, value));
                }
            }
            fm_join(&p)
        }
    };
    if !atomic_write(&fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!("set {}={} in {}\n", key, value, rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("set", t0, n, cf, None);
    Outcome::Done(0)
}

fn cmd_unset(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 2 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "unset") {
        return o;
    }
    let t0 = std::time::Instant::now();
    let (ref_, key) = (&args[0], &args[1]);
    let fp = match readpath::resolve(vault, ref_, "unset") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let text = match readpath::read_raw(vault, &fp, "unset") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let mut p = match fm_parts(&text) {
        Some(p) => p,
        None => {
            return crate::err::die(
                "unset",
                &format!("not-found: no frontmatter in {}", rel_of(vault, &fp)),
                None,
                1,
            );
        }
    };
    let stripped: Vec<String> = p
        .fm_lines
        .iter()
        .map(|l| l.trim_end_matches('\r').to_string())
        .collect();
    if block_scalar_key(&stripped, key) {
        return crate::err::die(
            "unset",
            &format!("refused: '{}' has a multi-line/block value", key),
            Some("edit the note directly (unset would orphan continuation lines)"),
            1,
        );
    }
    let prefix = format!("{}:", key);
    let kept: Vec<String> = p
        .fm_lines
        .iter()
        .filter(|l| !l.starts_with(&prefix))
        .cloned()
        .collect();
    if kept.len() == p.fm_lines.len() {
        return crate::err::die(
            "unset",
            &format!("not-found: no key {} in {}", key, rel_of(vault, &fp)),
            None,
            1,
        );
    }
    let removed_last = p.fm_lines.last().is_some_and(|l| l.starts_with(&prefix));
    p.fm_lines = kept;
    // only when the removed line was the last fm line does the new last line's own
    // terminator become eol2; otherwise kept lines and eol2 are exactly as read
    if removed_last {
        if let Some(last) = p.fm_lines.last_mut() {
            let cr = last.ends_with('\r');
            p.eol2 = if cr { "\r\n" } else { "\n" }.to_string();
            if cr {
                last.pop();
            }
        }
    }
    let new_content = fm_join(&p);
    if !atomic_write(&fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!("unset {} in {}\n", key, rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("unset", t0, n, cf, None);
    Outcome::Done(0)
}

fn cmd_append(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 2 && args.len() != 3 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "append") {
        return o;
    }
    let t0 = std::time::Instant::now();
    if args.len() == 3 {
        let (ref_, sid, text_arg) = (&args[0], &args[1], &args[2]);
        let fp = match readpath::resolve(vault, ref_, "append") {
            Ok(f) => f,
            Err(o) => return o,
        };
        let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
        let sig = match file_sig(&fp) {
            Some(s) => s,
            None => return Outcome::Fallback,
        };
        let text = match readpath::read_raw(vault, &fp, "append") {
            Ok(t) => t,
            Err(o) => return o,
        };
        let (lines, secs) = readpath::parse(&text);
        match readpath::find_sec(&lines, &secs, sid) {
            Ok((s, _kind)) => {
                // Delegates to appendsec under the canonical section id on one
                // guarded snapshot (mirrors cmd_append in src/vv_impl.py; a CAS
                // conflict hands off to python until D9 replaces silent retry).
                let sec_id = s.id.clone();
                let _ = readpath::SEL_KIND.set("id");
                let mut ins = s.end;
                while ins > s.start && lines[ins - 1].trim_matches(crate::err::py_space).is_empty()
                {
                    ins -= 1;
                }
                let payload: Vec<String> = text_arg
                    .replace("\r\n", "\n")
                    .split('\n')
                    .map(str::to_string)
                    .collect();
                let new_content = splice(&lines, ins, ins, &payload);
                if !atomic_write(&fp, &new_content, Some(sig)) {
                    return Outcome::Fallback;
                }
                let out = format!("appended to {} in {}\n", sec_id, rel_of(vault, &fp));
                let n = readpath::emit(&out);
                readpath::log_metrics("appendsec", t0, n, cf, Some("id"));
                return Outcome::Done(0);
            }
            Err(readpath::SecMiss::Ambiguous { .. }) => {
                return match readpath::find_sec_or_die(&lines, &secs, sid, ref_, "appendsec", false)
                {
                    Ok(_) => Outcome::Fallback,
                    Err(o) => o,
                };
            }
            Err(readpath::SecMiss::NotFound) => {
                let nxt = crate::err::next_from_table("append", &["NOTE", "TEXT"], args);
                return crate::err::die(
                    "append",
                    "usage: append takes 2 positional args, got 3 (TEXT is one argument; quote it; a section append is appendsec)",
                    Some(&nxt),
                    1,
                );
            }
        }
    }
    let (ref_, text_arg) = (&args[0], &args[1]);
    let fp = match readpath::resolve(vault, ref_, "append") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let cur = match readpath::read_raw(vault, &fp, "append") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let eol = last_eol(&cur);
    let sep = if cur.ends_with('\n') || cur.is_empty() {
        ""
    } else {
        eol
    };
    // the payload's own line breaks take the chosen terminator
    let payload = text_arg.replace("\r\n", "\n").replace('\n', eol);
    let new_content = format!("{}{}{}{}", cur, sep, payload, eol);
    if !atomic_write(&fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!("appended to {}\n", rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("append", t0, n, cf, None);
    Outcome::Done(0)
}

fn cmd_appendsec(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 3 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "appendsec") {
        return o;
    }
    let t0 = std::time::Instant::now();
    let (ref_, sid, text_arg) = (&args[0], &args[1], &args[2]);
    let fp = match readpath::resolve(vault, ref_, "appendsec") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let text = match readpath::read_raw(vault, &fp, "appendsec") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let (lines, secs) = readpath::parse(&text);
    let (s, kind) = match readpath::find_sec_or_die(&lines, &secs, sid, ref_, "appendsec", false) {
        Ok(v) => v,
        Err(o) => return o,
    };
    let mut ins = s.end;
    while ins > s.start && lines[ins - 1].trim_matches(crate::err::py_space).is_empty() {
        ins -= 1;
    }
    // the payload's own line breaks are normalised: each of its lines takes the chosen terminator
    let payload: Vec<String> = text_arg
        .replace("\r\n", "\n")
        .split('\n')
        .map(str::to_string)
        .collect();
    let new_content = splice(&lines, ins, ins, &payload);
    if !atomic_write(&fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!("appended to {} in {}\n", sid, rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("appendsec", t0, n, cf, Some(kind));
    Outcome::Done(0)
}

fn cmd_prepend(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 2 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "prepend") {
        return o;
    }
    let t0 = std::time::Instant::now();
    let (ref_, text_arg) = (&args[0], &args[1]);
    let fp = match readpath::resolve(vault, ref_, "prepend") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let cur = match readpath::read_raw(vault, &fp, "prepend") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let (fm, body, tail, bom) = split_fm_full(&cur);
    let new_content = if fm.is_none() {
        let rest = &cur[bom.len()..];
        let first = rest.split('\n').next().unwrap_or("");
        let eol = if first.ends_with('\r') && rest.contains('\n') {
            "\r\n"
        } else {
            "\n"
        };
        let ins = format!(
            "{}{}",
            text_arg.replace("\r\n", "\n").replace('\n', eol),
            eol
        );
        format!("{}{}{}", bom, ins, rest)
    } else {
        let eol = if tail == "\n" || tail == "\r\n" {
            tail.as_str()
        } else {
            last_eol(&cur)
        };
        let ins = format!(
            "{}{}",
            text_arg.replace("\r\n", "\n").replace('\n', eol),
            eol
        );
        let head_len = cur.len() - body.len();
        let sep = if tail.is_empty() { eol } else { "" };
        format!("{}{}{}{}", &cur[..head_len], sep, ins, body)
    };
    if !atomic_write(&fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!("prepended to {}\n", rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("prepend", t0, n, cf, None);
    Outcome::Done(0)
}

fn is_today_heading(title: &str) -> bool {
    let t = title.trim_matches(crate::err::py_space);
    if t.len() < 5 || !t.as_bytes()[..5].eq_ignore_ascii_case(b"today") {
        return false;
    }
    let rest = &t[5..];
    rest.is_empty()
        || rest
            .trim_start_matches(crate::err::py_space)
            .starts_with('(')
}

fn cmd_daily_append(vault: &Path, args: &[String]) -> Outcome {
    if args.len() != 1 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "daily-append") {
        return o;
    }
    let t0 = std::time::Instant::now();
    let text_arg = &args[0];
    let today = match std::env::var_os("VV_TODAY") {
        Some(v) if !v.is_empty() => match v.into_string() {
            Ok(s) => s,
            Err(_) => return Outcome::Fallback,
        },
        _ => match std::process::Command::new("date").arg("+%Y-%m-%d").output() {
            Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).trim().to_string(),
            _ => return Outcome::Fallback,
        },
    };
    if today.is_empty() || today.contains(['*', '?', '[', '/']) {
        return Outcome::Fallback;
    }
    let sd = vault.join("Standups");
    let mut hits: Vec<PathBuf> = Vec::new();
    match fs::read_dir(&sd) {
        Ok(rd) => {
            for entry in rd.flatten() {
                let os = entry.file_name();
                let Some(name) = os.to_str() else {
                    return Outcome::Fallback;
                };
                if !name.starts_with('.')
                    && name
                        .strip_suffix(".md")
                        .is_some_and(|stem| stem.contains(&today))
                {
                    hits.push(sd.join(name));
                }
            }
            hits.sort_by(|a, b| a.as_os_str().cmp(b.as_os_str()));
        }
        Err(e) if sd.is_dir() && e.kind() == std::io::ErrorKind::PermissionDenied => {
            return crate::err::die(
                "daily-append",
                "refused: cannot prove today's standup is absent — unreadable: Standups",
                Some("vv doctor"),
                1,
            );
        }
        Err(_) => {}
    }
    if hits.is_empty() {
        let suggested = format!("Standups/Standup {}", today);
        return crate::err::die(
            "daily-append",
            &format!("not-found: no standup note for {} under Standups/", today),
            Some(&format!(
                "vv new {} --template 'Daily Standup'",
                crate::err::q(&suggested, "NOTE")
            )),
            1,
        );
    }
    if hits.len() > 1 {
        return crate::err::die(
            "daily-append",
            &format!("ambiguous: {} standup notes for {}", hits.len(), today),
            Some(&format!("vv search {} --files", today)),
            1,
        );
    }
    let fp = &hits[0];
    let sig = match file_sig(fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let cur = match readpath::read_raw(vault, fp, "daily-append") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let eol = last_eol(&cur);
    let (lines, secs) = readpath::parse(&cur);
    let todays: Vec<&readpath::Sec> = secs
        .iter()
        .filter(|s| s.level == 2 && is_today_heading(&s.title))
        .collect();
    if todays.len() > 1 {
        let ids: Vec<&str> = todays.iter().map(|s| s.id.as_str()).collect();
        let r = rel_of(vault, fp);
        return crate::err::die(
            "daily-append",
            &format!(
                "ambiguous: {} Today sections ({})",
                todays.len(),
                ids.join(", ")
            ),
            Some(&format!("vv outline {}", crate::err::q(&r, "NOTE"))),
            1,
        );
    }
    if let Some(s) = todays.first() {
        let nxt = secs
            .iter()
            .find(|t| t.start > s.start && t.level > 0 && t.level <= 2)
            .map_or(lines.len(), |t| t.start);
        let mut ins = nxt;
        while ins > s.start && lines[ins - 1].trim_matches(crate::err::py_space).is_empty() {
            ins -= 1;
        }
        let payload: Vec<String> = text_arg
            .replace("\r\n", "\n")
            .split('\n')
            .map(str::to_string)
            .collect();
        let new_content = splice(&lines, ins, ins, &payload);
        if !atomic_write(fp, &new_content, Some(sig)) {
            return Outcome::Fallback;
        }
        let out = format!(
            "appended to {} ({}) in {}\n",
            s.id,
            s.title,
            rel_of(vault, fp)
        );
        let n = readpath::emit(&out);
        readpath::log_metrics("daily-append", t0, n, 0, Some("today"));
        return Outcome::Done(0);
    }
    let sep = if cur.ends_with('\n') || cur.is_empty() {
        ""
    } else {
        eol
    };
    let payload = text_arg.replace("\r\n", "\n").replace('\n', eol);
    let new_content = format!("{}{}{}{}", cur, sep, payload, eol);
    if !atomic_write(fp, &new_content, Some(sig)) {
        return Outcome::Fallback;
    }
    let out = format!(
        "appended to {} (no Today section — appended at end)\n",
        rel_of(vault, fp)
    );
    let n = readpath::emit(&out);
    readpath::log_metrics("daily-append", t0, n, 0, Some("eof"));
    Outcome::Done(0)
}

fn walk_templates(dir: &Path, tmpl: &str, out: &mut Vec<PathBuf>) -> bool {
    let rd = match fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(_) => return true,
    };
    for entry in rd.flatten() {
        let os = entry.file_name();
        let Some(name) = os.to_str() else {
            return false;
        };
        if name.starts_with('.') {
            continue;
        }
        let p = dir.join(name);
        let Ok(ft) = entry.file_type() else {
            return false;
        };
        let matches = name
            .strip_suffix(".md")
            .is_some_and(|stem| stem.starts_with(tmpl));
        if ft.is_symlink() {
            if p.is_dir() {
                return false; // symlinked dir inside Templates: let python handle cycles
            }
            if matches {
                out.push(p);
            }
        } else if ft.is_dir() {
            if matches {
                return false; // dir named `<tmpl>*.md` is a glob hit in python
            }
            if !walk_templates(&p, tmpl, out) {
                return false;
            }
        } else if matches {
            out.push(p);
        }
    }
    true
}

fn cmd_new(vault: &Path, args: &[String]) -> Outcome {
    let t0 = std::time::Instant::now();
    let mut path: Option<String> = None;
    let mut template: Option<String> = None;
    let mut kv: Vec<(String, String)> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        let a = &args[i];
        if let Some(flag_key) = a.strip_prefix("--") {
            let valid = a == "--template"
                || (crate::err::fm_key_ok(flag_key)
                    && !matches!(flag_key, "key" | "limit" | "vault" | "jsonl"));
            if !valid {
                return crate::err::die(
                    "new",
                    &format!(
                        "usage: new takes --KEY VALUE (the flag is the property name), got {}",
                        crate::err::q(a, "FLAG")
                    ),
                    Some("vv new --help"),
                    1,
                );
            }
            let Some(v) = args.get(i + 1) else {
                return crate::err::die(
                    "new",
                    &format!("usage: new flag {} needs a value", crate::err::q(a, "FLAG")),
                    Some("vv new --help"),
                    1,
                );
            };
            if v.starts_with("--") && crate::err::is_flag(v) {
                return crate::err::die(
                    "new",
                    &format!("usage: new flag {} needs a value", crate::err::q(a, "FLAG")),
                    Some("vv new --help"),
                    1,
                );
            }
            i += 1;
            if a == "--template" {
                template = Some(v.clone());
            } else if let Some(slot) = kv.iter_mut().find(|(k, _)| k == flag_key) {
                slot.1 = v.clone();
            } else {
                kv.push((flag_key.to_string(), v.clone()));
            }
        } else if path.is_none() {
            path = Some(a.clone());
        } else {
            return crate::err::die(
                "new",
                &format!(
                    "usage: new takes PATH, got extra positional '{}' (quote a multi-word PATH or VALUE)",
                    a
                ),
                Some("vv new --help"),
                1,
            );
        }
        i += 1;
    }
    let Some(path) = path.filter(|p| !p.is_empty()) else {
        return crate::err::die(
            "new",
            "usage: new PATH [--template NAME] [--KEY VALUE ...]",
            None,
            1,
        );
    };
    if let Err(o) = check_dirty_gate(vault, "new") {
        return o;
    }
    let rel_path = if path.ends_with(".md") {
        path
    } else {
        format!("{}.md", path)
    };
    let fp = match readpath::typed(vault, &rel_path) {
        Some(p) => p,
        None => {
            return crate::err::die(
                "new",
                &format!("escape: path leaves the vault: {}", rel_path),
                None,
                1,
            );
        }
    };
    if fp.exists() {
        return crate::err::die(
            "new",
            &format!("exists: {}", rel_of(vault, &fp)),
            Some("pick another name or edit it"),
            1,
        );
    }
    let mut content = String::new();
    if let Some(tmpl) = template.as_deref().filter(|s| !s.is_empty()) {
        if tmpl.starts_with('.') || tmpl.contains(['*', '?', '[', '/']) {
            return Outcome::Fallback;
        }
        let troot = vault.join("Templates");
        let mut hits: Vec<PathBuf> = Vec::new();
        if troot.is_dir() && !walk_templates(&troot, tmpl, &mut hits) {
            return Outcome::Fallback;
        }
        hits.sort_by(|a, b| a.as_os_str().cmp(b.as_os_str()));
        if hits.is_empty() {
            return crate::err::die(
                "new",
                &format!(
                    "not-found: no template matching '{}' under Templates/",
                    tmpl
                ),
                None,
                1,
            );
        }
        let exact: Vec<&PathBuf> = hits
            .iter()
            .filter(|h| {
                h.file_name()
                    .and_then(|n| n.to_str())
                    .and_then(|s| s.strip_suffix(".md"))
                    == Some(tmpl)
            })
            .collect();
        let chosen: &PathBuf = if exact.len() == 1 {
            exact[0]
        } else if !exact.is_empty() {
            let names: Vec<String> = exact
                .iter()
                .take(5)
                .map(|h| {
                    let r = rel_of(&troot, h);
                    r.strip_suffix(".md").unwrap_or(&r).to_string()
                })
                .collect();
            return crate::err::die(
                "new",
                &format!(
                    "ambiguous: template '{}' exists as {}",
                    tmpl,
                    names.join(" | ")
                ),
                Some("vv templates"),
                1,
            );
        } else if hits.len() > 1 {
            let names: Vec<String> = hits
                .iter()
                .take(5)
                .map(|h| {
                    h.file_name()
                        .and_then(|n| n.to_str())
                        .and_then(|s| s.strip_suffix(".md"))
                        .unwrap_or("")
                        .to_string()
                })
                .collect();
            return crate::err::die(
                "new",
                &format!(
                    "ambiguous: template '{}' matches {}",
                    tmpl,
                    names.join(" | ")
                ),
                Some("vv templates"),
                1,
            );
        } else {
            &hits[0]
        };
        content = match readpath::read_raw(vault, chosen, "new") {
            Ok(t) => t,
            Err(o) => return o,
        };
    }
    if !kv.is_empty()
        && fm_parts(&content).is_none()
        && content
            .trim_start_matches(BOM)
            .split('\n')
            .next()
            .unwrap_or("")
            .trim_end_matches('\r')
            == "---"
    {
        return crate::err::die(
            "new",
            "refused: template frontmatter is unterminated (no closing ---)",
            Some("fix the template, or create the note without --KEY flags"),
            1,
        );
    }
    for (k, v) in &kv {
        match fm_parts(&content) {
            None => {
                content = format!("---\n{}: {}\n---\n{}", k, v, content);
            }
            Some(mut p) => {
                let prefix = format!("{}:", k);
                match p.fm_lines.iter().position(|l| l.starts_with(&prefix)) {
                    Some(idx) => {
                        let cr = if p.fm_lines[idx].ends_with('\r') {
                            "\r"
                        } else {
                            ""
                        };
                        p.fm_lines[idx] = format!("{}: {}{}", k, v, cr);
                    }
                    None => {
                        match p.fm_lines.last_mut() {
                            Some(last) => {
                                if p.eol2 == "\r\n" {
                                    last.push('\r');
                                }
                            }
                            None => p.eol2 = p.eol1.clone(),
                        }
                        p.fm_lines.push(format!("{}: {}", k, v));
                    }
                }
                content = fm_join(&p);
            }
        }
    }
    if let Some(d) = fp.parent() {
        if !d.as_os_str().is_empty() && fs::create_dir_all(d).is_err() {
            return Outcome::Fallback;
        }
    }
    if !atomic_write_opts(&fp, &content, None, true) {
        return Outcome::Fallback;
    }
    let out = format!("created {}\n", rel_of(vault, &fp));
    let n = readpath::emit(&out);
    readpath::log_metrics("new", t0, n, 0, None);
    Outcome::Done(0)
}

// ---------- patch (phase 2) ----------
// STDIN ORDERING IS THE WHOLE TRICK (mirrors python exactly): every check that
// can Fallback runs BEFORE stdin is consumed — python re-reads stdin itself on
// fallback and nothing is lost. Only after the sha8 check passes is stdin
// read; from that point on, any failure re-feeds the captured bytes to python
// via a piped child instead of the bare exec (which would hand python an
// empty pipe and silently patch an empty body).
fn exec_python_with_stdin(vault: &Path, args: &[String], body: &[u8]) -> Outcome {
    use std::process::{Command, Stdio};
    if crate::readpath::from_py() {
        crate::refuse_hand_back();
        return Outcome::Done(1);
    }
    // the same entry and interpreter as every other hand-off
    let Some((python, vv)) = crate::python_launch() else {
        return Outcome::Done(1);
    };
    let mut argv: Vec<String> = vec!["patch".into()];
    argv.extend(args.iter().cloned());
    let child = Command::new(&python)
        .arg(&vv)
        .arg("--vault")
        .arg(vault)
        .args(&argv)
        .env("VV_NATIVE_T0_NS", crate::readpath::start_ns())
        .stdin(Stdio::piped())
        .spawn();
    let mut child = match child {
        Ok(c) => c,
        Err(_) => {
            crate::python_unavailable(&python);
            return Outcome::Done(1);
        }
    };
    if let Some(mut si) = child.stdin.take() {
        let _ = si.write_all(body);
    }
    match child.wait() {
        Ok(s) => Outcome::Done(s.code().unwrap_or(1)),
        Err(_) => Outcome::Done(1),
    }
}

fn cmd_patch(vault: &Path, args: &[String]) -> Outcome {
    let t0 = std::time::Instant::now();
    if args.len() != 3 {
        return Outcome::Fallback;
    }
    if let Err(o) = check_dirty_gate(vault, "patch") {
        return o;
    }
    let (ref_, sid, expect) = (&args[0], &args[1], &args[2]);
    let fp = match crate::readpath::resolve(vault, ref_, "patch") {
        Ok(f) => f,
        Err(o) => return o,
    };
    let cf = fs::metadata(&fp).map(|m| m.len()).unwrap_or(0);
    let sig = match file_sig(&fp) {
        Some(s) => s,
        None => return Outcome::Fallback,
    };
    let text = match crate::readpath::read_raw(vault, &fp, "patch") {
        Ok(t) => t,
        Err(o) => return o,
    };
    let (lines, secs) = crate::readpath::parse(&text);
    let (s, kind) = match crate::readpath::find_sec_or_die(&lines, &secs, sid, ref_, "patch", false)
    {
        Ok(v) => v,
        Err(o) => return o,
    };
    if s.id == "H0" && s.end > 0 && crate::readpath::fm_bounds(&lines) > 0 {
        return crate::err::die(
            "patch",
            "refused: H0 contains frontmatter",
            Some("vv set/unset (patch would rewrite YAML as body)"),
            1,
        );
    }
    let cur = crate::readpath::sec_text(&lines, s);
    let got_sha = crate::readpath::sha8(&cur);
    if got_sha != *expect {
        // Mirrors cmd_patch in src/vv_impl.py verbatim (raw stderr write, out_bytes=0, exit 3).
        eprintln!(
            "stale: {} is {}, expected {} — re-outline",
            sid, got_sha, expect
        );
        crate::readpath::log_error("patch", Some("stale"), 3, 0);
        return Outcome::Done(3);
    }
    // ---- point of no return: consume stdin ----
    let mut raw = Vec::new();
    if std::io::Read::read_to_end(&mut std::io::stdin(), &mut raw).is_err() {
        // a body that could not be read whole is not a body: forwarding the
        // bytes that did arrive would let python patch a truncated section
        return crate::err::die(
            "patch",
            "io: could not read the replacement body from stdin",
            Some("re-run with the body on stdin"),
            1,
        );
    }
    let body_str = match String::from_utf8(raw.clone()) {
        Ok(b) => b,
        Err(_) => return exec_python_with_stdin(vault, args, &raw),
    };
    let mut body = body_str.replace("\r\n", "\n");
    if body.ends_with('\n') {
        body.pop();
    }
    let body_lines: Vec<String> = if body.is_empty() && s.end == s.start {
        Vec::new()
    } else {
        body.split('\n').map(|x| x.to_string()).collect()
    };
    let new_text = splice(&lines, s.start, s.end, &body_lines);
    if !atomic_write(&fp, &new_text, Some(sig)) {
        return exec_python_with_stdin(vault, args, &raw);
    }
    let rel = rel_of(vault, &fp);
    let n = crate::readpath::emit(&format!(
        "patched {} in {} ({}B -> {}B)\n",
        sid,
        rel,
        cur.len(), // UTF-8 bytes, matching python's encode() count
        body.len()
    ));
    crate::readpath::log_metrics("patch", t0, n, cf, Some(kind));
    Outcome::Done(0)
}

pub fn run(cmd: &str, args: &[String], vault: &Path) -> Outcome {
    match cmd {
        "set" => cmd_set(vault, args),
        "unset" => cmd_unset(vault, args),
        "append" => cmd_append(vault, args),
        "appendsec" => cmd_appendsec(vault, args),
        "prepend" => cmd_prepend(vault, args),
        "daily-append" => cmd_daily_append(vault, args),
        "new" => cmd_new(vault, args),
        "patch" => cmd_patch(vault, args),
        _ => Outcome::Fallback,
    }
}
