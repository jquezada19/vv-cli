// cache.rs — native vvidx link cache (rewrite phase 2, 2026-08-27).
//
// Own file, own format, disposable: `~/.cache/vv/index/<sha16>.vvidx`, TSV,
// version-headed, delete-don't-repair. NEVER shares python's SQLite DB (two
// writers on one cache is how caches lie). Freshness = per-invocation stat
// walk diffed by (mtime_ns, size, ino) EQUALITY + git's racily-clean re-hash
// (sha256, stored per file) for anything whose mtime ties the commit stamp.
// Any doubt at all -> None, and the caller uses its parity-proven live scan.
use crate::readpath::sha256_hex;
use std::borrow::Cow;
use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

const VERSION: &str = "3";
const SLOP_NS: u128 = 2_000_000_000;

pub struct FileLinks {
    pub utf8_ok: bool,
    pub links: Vec<(char, String)>, // (kind w/m, raw target) — lossy-lexed
    sha: String,                    // content identity, computed at lex time
}

struct Row {
    mtime: u128,
    size: u64,
    ino: u64,
    sha: String,
}

fn cache_path(vault: &Path) -> Option<PathBuf> {
    // Two of python's isolation knobs: VV_NO_INDEX disables the cache and
    // VV_INDEX_ROOT relocates it (a test suite can point both engines at one
    // throwaway dir so its fixture vaults do not litter ~/.cache/vv/index —
    // hundreds of stale .vvidx files by 2026-09). Python's third rule (journal
    // root set ⇒ no index) is NOT mirrored: the cache-torture suite relies
    // on a HOME-redirected native cache under exactly that condition.
    // yagni: revisit if tests/test_torture_cache.py stops needing that.
    // None = live scan, never a wrong answer.
    // python: `or` — an exported-but-EMPTY variable means unset (an empty
    // VV_INDEX_ROOT joined to a relative path dropped the cache into the CWD)
    let nonempty = |k: &str| std::env::var_os(k).filter(|v| !v.is_empty());
    if nonempty("VV_NO_INDEX").is_some() {
        return None;
    }
    let index_root = nonempty("VV_INDEX_ROOT");
    let real = fs::canonicalize(vault).ok()?;
    let key = &sha256_hex(real.to_string_lossy().as_bytes())[..16];
    let dir = match index_root {
        Some(r) => PathBuf::from(r),
        None => PathBuf::from(std::env::var_os("HOME")?).join(".cache/vv/index"),
    };
    Some(dir.join(format!("{}.vvidx", key)))
}

/// Integrity checksum over the cache body. Guards against a TORN WRITE, not an
/// adversary, so it is not cryptographic — but it IS on every read, so it runs
/// 8 bytes at a time. Byte-at-a-time FNV-1a measured 1.75 ms over this vault's
/// 1.2 MB body; that cost is charged to every invocation, not just writes.
fn fnv1a64(b: &[u8]) -> u64 {
    let mut h: u64 = 0x9e3779b97f4a7c15 ^ (b.len() as u64);
    let (chunks, rest) = b.as_chunks::<8>();
    for w in chunks {
        let v = u64::from_le_bytes(*w);
        h ^= v.wrapping_mul(0xff51afd7ed558ccd);
        h = h.rotate_left(31).wrapping_mul(0xc4ceb9fe1a85ec53);
    }
    for &x in rest {
        h = (h ^ x as u64).wrapping_mul(0x100000001b3);
    }
    h
}

fn esc(s: &str) -> Cow<'_, str> {
    if !s
        .bytes()
        .any(|b| matches!(b, b'\\' | b'\t' | b'\n' | b'\r'))
    {
        return Cow::Borrowed(s);
    }
    let mut out = String::with_capacity(s.len() + 4);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ => out.push(c),
        }
    }
    Cow::Owned(out)
}

fn unesc(s: &str) -> Cow<'_, str> {
    if !s.as_bytes().contains(&b'\\') {
        return Cow::Borrowed(s);
    }
    let mut out = String::with_capacity(s.len());
    let mut it = s.chars();
    while let Some(c) = it.next() {
        if c == '\\' {
            match it.next() {
                Some('t') => out.push('\t'),
                Some('n') => out.push('\n'),
                Some('r') => out.push('\r'),
                Some('\\') => out.push('\\'),
                Some(x) => {
                    out.push('\\');
                    out.push(x);
                }
                None => out.push('\\'),
            }
        } else {
            out.push(c);
        }
    }
    Cow::Owned(out)
}

/// Split off and check the integrity footer; returns the body, or None if the
/// file is truncated/torn (caller rebuilds).
fn verify(t: &str) -> Option<usize> {
    let end = t.rfind("\nvvidx-end\t")?;
    let body = &t[..end + 1];
    let mut sp = t[end + 1..].trim_end_matches('\n').split('\t');
    if sp.next() != Some("vvidx-end") {
        return None;
    }
    let len_s = sp.next()?;
    let hash_s = sp.next()?;
    if sp.next().is_some() {
        return None;
    }
    if len_s.parse::<usize>().ok()? != body.len() {
        return None;
    }
    if u64::from_str_radix(hash_s, 16).ok()? != fnv1a64(body.as_bytes()) {
        return None;
    }
    Some(end + 1) // body is t[..this]; no copy
}

fn lex_file(vault: &Path, rp: &str) -> Option<FileLinks> {
    let bytes = fs::read(vault.join(rp)).ok()?;
    let sha = sha256_hex(&bytes);
    let text = String::from_utf8_lossy(&bytes);
    let utf8_ok = matches!(text, Cow::Borrowed(_));
    Some(FileLinks {
        utf8_ok,
        links: crate::graph::active_links(&text),
        sha,
    })
}

fn lex_many(vault: &Path, rps: &[&str]) -> Option<Vec<(String, FileLinks)>> {
    if rps.len() <= 4 {
        let mut out = Vec::with_capacity(rps.len());
        for &rp in rps {
            out.push((rp.to_string(), lex_file(vault, rp)?));
        }
        return Some(out);
    }
    let nthreads = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4)
        .min(8)
        .min(rps.len())
        .max(1);
    let chunk = rps.len().div_ceil(nthreads).max(1);
    std::thread::scope(|s| {
        let mut handles = Vec::with_capacity(nthreads);
        for part in rps.chunks(chunk) {
            handles.push(s.spawn(move || {
                let mut local = Vec::with_capacity(part.len());
                for &rp in part {
                    let fl = lex_file(vault, rp)?;
                    local.push((rp.to_string(), fl));
                }
                Some(local)
            }));
        }
        let mut out = Vec::with_capacity(rps.len());
        for h in handles {
            let local = h.join().ok()??;
            out.extend(local);
        }
        Some(out)
    })
}

/// Fresh link map for the vault using a caller-supplied `(mtime_ns, size, ino)`
/// map from a single walk, or None (caller live-scans).
pub fn links_map_with_disk(
    vault: &Path,
    disk: &HashMap<String, (u128, u64, u64)>,
) -> Option<HashMap<String, FileLinks>> {
    let mut __m = std::time::Instant::now();
    let cp = cache_path(vault)?;
    let mut rows: HashMap<String, Row> = HashMap::with_capacity(disk.len());
    let mut links: HashMap<String, FileLinks> = HashMap::with_capacity(disk.len());
    let mut stamp: u128 = 0;
    if let Some((t, blen)) = fs::read_to_string(&cp).ok().and_then(|t| {
        let b = verify(&t)?;
        Some((t, b))
    }) {
        prof("cache_read", __m);
        __m = std::time::Instant::now();
        let mut ok = false;
        let mut cur_rp: Option<String> = None;
        let mut cur_fl: Option<FileLinks> = None;
        for (i, line) in t[..blen].lines().enumerate() {
            let mut sp = line.split('\t');
            let Some(tag) = sp.next() else {
                return rebuild(vault, &cp, disk);
            };
            if i == 0 {
                if tag == "vvidx" && sp.next() == Some(VERSION) {
                    if let (Some(st_s), None) = (sp.next(), sp.next()) {
                        stamp = st_s.parse().ok()?;
                        ok = true;
                        continue;
                    }
                }
                break; // wrong version/corrupt header: rebuild below
            }
            match tag {
                "F" => {
                    let (Some(f1), Some(f2), Some(f3), Some(f4), Some(f5), Some(f6), None) = (
                        sp.next(),
                        sp.next(),
                        sp.next(),
                        sp.next(),
                        sp.next(),
                        sp.next(),
                        sp.next(),
                    ) else {
                        return rebuild(vault, &cp, disk);
                    };
                    if let (Some(prev_rp), Some(prev_fl)) = (cur_rp.take(), cur_fl.take()) {
                        links.entry(prev_rp).or_insert(prev_fl);
                    }
                    let rp = unesc(f1).into_owned();
                    let sha = f5.to_string();
                    rows.insert(
                        rp.clone(),
                        Row {
                            mtime: f2.parse().ok()?,
                            size: f3.parse().ok()?,
                            ino: f4.parse().ok()?,
                            sha: sha.clone(),
                        },
                    );
                    if !links.contains_key(&rp) {
                        cur_fl = Some(FileLinks {
                            utf8_ok: f6 == "1",
                            links: Vec::new(),
                            sha,
                        });
                        cur_rp = Some(rp);
                    }
                }
                "L" => {
                    let (Some(f1), Some(f2), Some(f3), None) =
                        (sp.next(), sp.next(), sp.next(), sp.next())
                    else {
                        return rebuild(vault, &cp, disk);
                    };
                    let kind = if f2 == "w" { 'w' } else { 'm' };
                    let rp_cow = unesc(f1);
                    if cur_rp.as_deref() == Some(rp_cow.as_ref()) {
                        if let Some(fl) = cur_fl.as_mut() {
                            fl.links.push((kind, unesc(f3).into_owned()));
                        }
                    } else if let Some(fl) = links.get_mut(rp_cow.as_ref()) {
                        fl.links.push((kind, unesc(f3).into_owned()));
                    } // an L row before its F row: corrupt — but harmless to drop
                }
                _ => return rebuild(vault, &cp, disk), // corrupt row: full rebuild
            }
        }
        if let (Some(prev_rp), Some(prev_fl)) = (cur_rp.take(), cur_fl.take()) {
            links.entry(prev_rp).or_insert(prev_fl);
        }
        if !ok {
            return rebuild(vault, &cp, disk);
        }
    } else {
        return rebuild(vault, &cp, disk);
    }
    prof("tsv_parse", __m);
    __m = std::time::Instant::now();
    // diff: equality on the triple; racily-clean re-hash near the stamp
    let mut changed: Vec<String> = Vec::new();
    let mut racy: Vec<(&str, &str)> = Vec::new();
    for (rp, st) in disk {
        match rows.get(rp) {
            None => changed.push(rp.clone()),
            Some(r) => {
                if (r.mtime, r.size, r.ino) != (st.0, st.1, st.2) {
                    changed.push(rp.clone());
                } else if st.0 + SLOP_NS >= stamp {
                    racy.push((rp.as_str(), r.sha.as_str()));
                }
            }
        }
    }
    if !racy.is_empty() {
        if racy.len() <= 4 {
            for (rp, expect_sha) in racy {
                let sha = sha256_hex(&fs::read(vault.join(rp)).ok()?);
                if sha != expect_sha {
                    changed.push(rp.to_string());
                }
            }
        } else {
            let nthreads = std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(4)
                .min(8)
                .min(racy.len())
                .max(1);
            let chunk = racy.len().div_ceil(nthreads).max(1);
            let racy_changed: Option<Vec<String>> = std::thread::scope(|s| {
                let mut handles = Vec::with_capacity(nthreads);
                for part in racy.chunks(chunk) {
                    handles.push(s.spawn(move || {
                        let mut local = Vec::new();
                        for &(rp, expect_sha) in part {
                            let bytes = fs::read(vault.join(rp)).ok()?;
                            if sha256_hex(&bytes) != expect_sha {
                                local.push(rp.to_string());
                            }
                        }
                        Some(local)
                    }));
                }
                let mut out = Vec::new();
                for h in handles {
                    out.extend(h.join().ok()??);
                }
                Some(out)
            });
            changed.extend(racy_changed?);
        }
    }
    let gone: Vec<String> = rows
        .keys()
        .filter(|k| !disk.contains_key(*k))
        .cloned()
        .collect();
    prof("diff", __m);
    __m = std::time::Instant::now();
    if changed.is_empty() && gone.is_empty() {
        prof("nchanged=0", __m);
        return Some(links);
    }
    for rp in &gone {
        links.remove(rp);
        rows.remove(rp);
    }
    let changed_refs: Vec<&str> = changed.iter().map(String::as_str).collect();
    for (rp, fl) in lex_many(vault, &changed_refs)? {
        links.insert(rp, fl);
    }
    if std::env::var_os("VV_PROF").is_some() {
        eprintln!("PROF\tnchanged\t{}", changed.len());
    }
    prof("lex_changed", __m);
    __m = std::time::Instant::now();
    write_cache(&cp, disk, &links, vault)?;
    prof("cache_write", __m);
    Some(links)
}

fn rebuild(
    vault: &Path,
    cp: &Path,
    disk: &HashMap<String, (u128, u64, u64)>,
) -> Option<HashMap<String, FileLinks>> {
    let rps: Vec<&str> = disk.keys().map(String::as_str).collect();
    let lexed = lex_many(vault, &rps)?;
    let mut links = HashMap::with_capacity(lexed.len());
    for (rp, fl) in lexed {
        links.insert(rp, fl);
    }
    write_cache(cp, disk, &links, vault)?;
    Some(links)
}

fn write_cache(
    cp: &Path,
    disk: &HashMap<String, (u128, u64, u64)>,
    links: &HashMap<String, FileLinks>,
    _vault: &Path,
) -> Option<()> {
    let __w = std::time::Instant::now();
    fs::create_dir_all(cp.parent()?).ok()?;
    let now: u128 = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_nanos();
    use std::fmt::Write as _;
    let mut buf = String::with_capacity(1 << 21);
    let _ = writeln!(buf, "vvidx\t{}\t{}", VERSION, now);
    let mut rps: Vec<&String> = links.keys().collect();
    rps.sort();
    for rp in rps {
        let fl = &links[rp];
        let (mt, sz, ino) = *disk.get(rp)?;
        let e_rp = esc(rp);
        let _ = writeln!(
            buf,
            "F\t{}\t{}\t{}\t{}\t{}\t{}",
            e_rp,
            mt,
            sz,
            ino,
            fl.sha,
            if fl.utf8_ok { "1" } else { "0" }
        );
        for (k, t) in &fl.links {
            let _ = writeln!(buf, "L\t{}\t{}\t{}", e_rp, k, esc(t));
        }
    }
    prof("  w:format", __w);
    let __w2 = std::time::Instant::now();
    // Integrity footer. Without it a crash can leave a RECORD-ALIGNED PREFIX:
    // valid header, every surviving row well-formed, and an F row whose own
    // trailing L rows were lost. That file passes the per-file (mtime,size,ino)
    // check — so it is never re-lexed — and silently serves missing links.
    // Demonstrated 2026-08-27 (a dropped backlink python still found), which is
    // why the fsync below could only be removed once this footer existed.
    let body_len = buf.len();
    let h = fnv1a64(buf.as_bytes());
    let _ = writeln!(buf, "vvidx-end\t{}\t{:016x}", body_len, h);

    let tmp = cp.with_extension("vvidx.tmp");
    let mut f = fs::File::create(&tmp).ok()?;
    f.write_all(buf.as_bytes()).ok()?;
    prof("  w:write", __w2);
    let __w3 = std::time::Instant::now();
    // no fsync: disposable, delete-don't-repair cache; rename() is atomic
    if std::env::var_os("VV_FSYNC").is_some() {
        f.sync_all().ok();
    }
    prof("  w:fsync", __w3);
    let __w4 = std::time::Instant::now();
    fs::rename(&tmp, cp).ok()?;
    prof("  w:rename", __w4);
    Some(())
}

// --- experiment-only instrumentation (VV_PROF=1 -> stderr phase timings) ---
pub fn prof(label: &str, t: std::time::Instant) {
    if std::env::var_os("VV_PROF").is_some() {
        eprintln!("PROF\t{}\t{:.3}", label, t.elapsed().as_secs_f64() * 1000.0);
    }
}
