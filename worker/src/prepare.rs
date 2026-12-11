use anyhow::{bail, ensure, Context, Result};
use csv::{ByteRecord, Reader, Writer};
use indexmap::IndexMap;
use rayon::prelude::*;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeSet, HashMap},
    fs::{self, File},
    os::unix::fs::symlink,
    path::{Path, PathBuf},
};

fn text<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    v[k].as_str().with_context(|| format!("Missing {k}"))
}
fn verify(m: &Value, source: &Path) -> Result<()> {
    let mut files = Vec::new();
    for (key, base) in [
        ("input_sha256", source),
        ("model_sha256", Path::new("/")),
        ("code_sha256", Path::new("/")),
    ] {
        for (name, expected) in m[key].as_object().into_iter().flatten() {
            files.push((base.join(name), name, expected));
        }
    }
    // Limit simultaneous readers on the shared filesystem, even on large nodes.
    let readers = rayon::current_num_threads().min(4);
    files
        .par_chunks(files.len().div_ceil(readers).max(1))
        .try_for_each(|group| -> Result<()> {
            for (path, name, expected) in group {
                let mut hash = Sha256::new();
                std::io::copy(
                    &mut File::open(path).with_context(|| format!("Reading {}", path.display()))?,
                    &mut hash,
                )?;
                ensure!(
                    expected.as_str() == Some(&format!("{:x}", hash.finalize())),
                    "Experiment input changed after submission ({name})"
                );
            }
            Ok(())
        })?;
    Ok(())
}
struct Selection<'a> {
    roots: BTreeSet<&'a str>,
    kind: &'a str,
    point: bool,
}
fn column(header: &ByteRecord, name: &[u8]) -> Result<usize> {
    header
        .iter()
        .position(|s| s == name)
        .with_context(|| format!("Missing CSV column {}", String::from_utf8_lossy(name)))
}
fn build(source: &Path, dest: &Path, sel: &Selection) -> Result<()> {
    let (nodes, edges) = match sel.kind {
        "minnie" => (Some("column/nodes.csv"), "column/edges.csv"),
        "l23" => (None, "L23_all.csv"),
        "cortical-archive" => (Some("cells.csv"), "contacts.csv"),
        _ => bail!("Unknown dataset kind"),
    };
    let indices: HashMap<&[u8], usize> = sel
        .roots
        .iter()
        .enumerate()
        .map(|(i, s)| (s.as_bytes(), i))
        .collect();
    let mut inhibitory = vec![false; indices.len()];
    if let Some(nodes) = nodes {
        let mut reader = Reader::from_path(source.join(nodes))?;
        let header = reader.byte_headers()?.clone();
        let id = column(&header, b"root_id")?;
        let ei = column(&header, b"ei_class")?;
        let mut writer = Writer::from_path(dest.join(if sel.kind == "minnie" {
            "nodes.csv"
        } else {
            "cells.csv"
        }))?;
        writer.write_byte_record(&header)?;
        let mut row = ByteRecord::new();
        while reader.read_byte_record(&mut row)? {
            if let Some(&i) = indices.get(&row[id]) {
                inhibitory[i] = &row[ei] == b"I";
                writer.write_byte_record(&row)?;
            }
        }
        writer.flush()?;
    }
    let mut reader = Reader::from_path(source.join(edges))?;
    let header = reader.byte_headers()?.clone();
    let pre = column(&header, b"pre_pt_root_id")?;
    let post = column(&header, b"post_pt_root_id")?;
    let count = header.iter().position(|s| s == b"n_syn");
    let mut writer = if sel.point {
        None
    } else {
        let mut w = Writer::from_path(dest.join(if sel.kind == "minnie" {
            "edges.csv"
        } else {
            "L23_all.csv"
        }))?;
        w.write_byte_record(&header)?;
        Some(w)
    };
    let mut pairs = IndexMap::<(usize, usize), u64>::new();
    let mut total = 0u64;
    // Keep CSV quoting (including embedded newlines) in the reader. Reuse a
    // bounded batch and process chunks in source order when merging their output.
    let mut batch = vec![ByteRecord::new(); 8192];
    loop {
        let mut used = 0;
        while used < batch.len() && reader.read_byte_record(&mut batch[used])? {
            used += 1;
        }
        if used == 0 {
            break;
        }
        total += used as u64;
        let chunks = batch[..used].par_chunks(256);
        if let Some(w) = &mut writer {
            let matches: Vec<Vec<&ByteRecord>> = chunks
                .map(|rows| {
                    rows.iter()
                        .filter(|row| {
                            indices.contains_key(&row[pre]) && indices.contains_key(&row[post])
                        })
                        .collect()
                })
                .collect();
            for row in matches.into_iter().flatten() {
                w.write_byte_record(row)?;
            }
        } else {
            let partial: Result<Vec<_>> = chunks
                .map(|rows| -> Result<_> {
                    let mut local = IndexMap::<(usize, usize), u64>::new();
                    for row in rows {
                        if let (Some(&a), Some(&b)) =
                            (indices.get(&row[pre]), indices.get(&row[post]))
                        {
                            let n = match count {
                                Some(i) => std::str::from_utf8(&row[i])?.parse()?,
                                None => 1,
                            };
                            let value = local.entry((a, b)).or_default();
                            *value = value.checked_add(n).context("Contact count overflow")?;
                        }
                    }
                    Ok(local)
                })
                .collect();
            for chunk in partial? {
                for (pair, n) in chunk {
                    let value = pairs.entry(pair).or_default();
                    *value = value.checked_add(n).context("Contact count overflow")?;
                }
            }
        }
    }
    if let Some(w) = &mut writer {
        w.flush()?;
    }
    if sel.point {
        let mut out = std::io::BufWriter::new(File::create(dest.join("wiring.json"))?);
        use std::io::Write;
        serde_json::to_writer(
            &mut out,
            &json!({"pairs":pairs.into_iter().map(|((a,b),n)|[a as u64,b as u64,n]).collect::<Vec<_>>(),"inhibitory":inhibitory}),
        )?;
        out.flush()?;
    }
    if sel.kind == "minnie" && !sel.point {
        fs::copy(
            source.join("column/summary.json"),
            dest.join("summary.json"),
        )?;
    }
    fs::write(
        dest.join("selection.json"),
        serde_json::to_vec(&json!({"all_table_contacts":total}))?,
    )?;
    Ok(())
}
pub fn prepare(input: &str, output: &Path, sweep_parent: Option<PathBuf>) -> Result<()> {
    let m: Value = serde_json::from_str(input)?;
    let source = Path::new(text(&m, "data")?).canonicalize()?;
    verify(&m, &source)?;
    let spec = &m["experiment"];
    let kind = m["dataset_kind"].as_str().unwrap_or(text(spec, "dataset")?);
    let roots = spec["simulate"]
        .as_array()
        .context("Missing simulate list")?
        .iter()
        .map(|v| {
            let id = v.as_str().context("Invalid root ID")?;
            ensure!(
                !id.is_empty() && id.len() <= 20 && id.bytes().all(|b| b.is_ascii_digit()),
                "Invalid root ID"
            );
            Ok(id)
        })
        .collect::<Result<BTreeSet<_>>>()?;
    let sel = Selection {
        point: matches!(
            m["model_runtime"].as_str().unwrap_or(text(spec, "model")?),
            "hh" | "lif"
        ),
        kind,
        roots,
    };
    let tmp = tempfile::Builder::new()
        .prefix(".inputs-")
        .tempdir_in(output)?;
    let sweep = m["sweep"]["id"]
        .as_str()
        .filter(|id| id.len() == 32 && id.bytes().all(|b| b.is_ascii_hexdigit()));
    if let (Some(parent), Some(id)) = (sweep_parent, sweep) {
        let key = json!([1, source, kind, sel.point, sel.roots, m["input_sha256"]]);
        let digest = Sha256::digest(serde_json::to_vec(&key)?);
        let dir = parent.join("sweeps").join(format!("{id}.inputs"));
        fs::create_dir_all(&dir)?;
        let base = dir.join(format!("{digest:x}"));
        let lock = File::options()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(base.with_extension("lock"))?;
        lock.lock()?;
        if !base.is_dir() {
            let staged = tempfile::tempdir_in(&dir)?;
            build(&source, staged.path(), &sel)?;
            fs::rename(staged.path(), &base)?;
        }
        for entry in fs::read_dir(&base)? {
            let entry = entry?;
            let to = tmp.path().join(entry.file_name());
            if fs::hard_link(entry.path(), &to).is_err() {
                fs::copy(entry.path(), to)?;
            }
        }
    } else {
        build(&source, tmp.path(), &sel)?;
    }
    if !sel.point {
        if kind == "minnie" {
            for (name, v) in [
                (
                    "stimulus.json",
                    json!({"stimulus":{"cells":spec["stimulate"]}}),
                ),
                ("branch_roots.json", spec["branches"].clone()),
            ] {
                fs::write(tmp.path().join(name), serde_json::to_vec(&v)?)?;
            }
        } else {
            let swc = source.join(if kind == "l23" { "SWC_L23" } else { "swc" });
            let target = tmp.path().join("SWC_L23");
            fs::create_dir(&target)?;
            for id in sel.roots {
                let file = format!("{id}.swc");
                symlink(swc.join(&file), target.join(file))?;
            }
        }
    }
    fs::rename(tmp.path(), output.join("_inputs"))?;
    Ok(())
}
