//! Publish one replay only after every rank and the optional encoder succeed.
use crate::{execution::Execution, recordings::Recordings};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet},
    fs::{self, File},
    io::BufReader,
    path::{Path, PathBuf},
    process::Command,
};

fn read(path: PathBuf) -> Result<Value> {
    serde_json::from_reader(BufReader::new(File::open(&path)?))
        .with_context(|| format!("Reading {}", path.display()))
}

fn count(v: &Value) -> Result<u64> {
    v.as_u64().context("Missing rank counter")
}

fn combine(parts: &[Value], output: &Path) -> Result<Value> {
    let mut result = parts[0].clone();
    result.as_object_mut().unwrap().remove("mpi_rank");
    result["shared_construction"] = json!(output);
    for key in [
        "neurons",
        "sections",
        "segments",
        "anatomical_contact_count",
        "synaptic_receptor_objects",
        "directed_pairs",
        "recorded_neuronal_spikes",
        "cells_with_spikes",
        "nonstimulated_cell_spikes",
        "resident_ram_bytes_after_simulation",
    ] {
        result[key] = json!(parts.iter().map(|p| count(&p[key])).sum::<Result<u64>>()?);
    }
    for key in [
        "construction_seconds",
        "initialization_seconds",
        "solve_seconds",
    ] {
        let mut longest = 0.0_f64;
        for part in parts {
            longest = longest.max(part[key].as_f64().context("Missing rank timing")?);
        }
        result[key] = json!(longest);
    }
    for key in [
        "contacts_by_presynaptic_anatomical_class",
        "spikes_by_anatomical_ei_class",
        "zero_conductance_segment_instances_removed",
    ] {
        let mut totals = BTreeMap::new();
        for part in parts {
            for (name, v) in part[key].as_object().context("Missing rank counts")? {
                *totals.entry(name).or_insert(0u64) += count(v)?;
            }
        }
        result[key] = json!(totals);
    }
    for key in ["per_section_nseg", "compartments_by_cell"] {
        if result[key].is_null() {
            continue;
        }
        let mut cells = BTreeMap::new();
        for p in parts {
            for (id, v) in p[key].as_object().context("Missing cell counts")? {
                ensure!(cells.insert(id, v).is_none(), "Duplicate cell count");
            }
        }
        ensure!(
            cells.len() as u64 == count(&result["neurons"])?,
            "Incomplete compartment counts"
        );
        result[key] = json!(cells);
    }
    if !result["compartment_counts"].is_null() {
        let target = count(&result["compartment_counts"]["target_per_cell"])?;
        let counts = result["compartments_by_cell"]
            .as_object()
            .context("Missing counts")?
            .values()
            .map(count)
            .collect::<Result<Vec<_>>>()?;
        result["compartment_counts"] = json!({"target_per_cell":target,"total":counts.iter().sum::<u64>(),
            "min_per_cell":counts.iter().min(),"max_per_cell":counts.iter().max(),"cells_above_target":counts.iter().filter(|&&v|v>target).count()});
    }
    let mut loads = vec![];
    for p in parts {
        loads.extend(
            p["segments_per_thread"]
                .as_array()
                .context("Missing thread loads")?,
        );
    }
    result["segments_per_thread"] = json!(loads);
    for name in ["nodes.csv", "edges.csv", "summary.json"] {
        let mut hash = Sha256::new();
        std::io::copy(
            &mut File::open(output.join("_inputs").join(name))?,
            &mut hash,
        )?;
        result["input_hashes"][name] = json!(format!("{:x}", hash.finalize()));
    }
    Ok(result)
}

fn capture(
    work: &Path,
    rank: usize,
    owned: &[String],
    segments: u64,
    merged: &mut Value,
) -> Result<()> {
    let folder = work.join(format!("rank{rank:04}"));
    let part = read(folder.join("capture.json"))?;
    if rank == 0 {
        *merged = part.clone();
        merged["somas"] = json!({});
        merged["compartments"] = json!(0);
        merged["shards"] = json!([]);
    }
    for key in ["times", "onset", "pulse", "field_v_m", "field_onset", "field_pulse"] {
        ensure!(merged[key] == part[key], "Video ranks disagree on {key}");
    }
    let offset = count(&merged["compartments"])?;
    ensure!(
        count(&part["compartments"])? == segments
            && part["somas"].as_object().context("Missing somas")?.len() == owned.len(),
        "Invalid video counts"
    );
    for id in owned {
        let mut soma = part["somas"][id].clone();
        let i = count(&soma["compartment"])?;
        ensure!(i < segments, "Invalid local soma offset");
        soma["compartment"] = json!(i + offset);
        merged["somas"][id] = soma;
    }
    merged["compartments"] = json!(offset + segments);
    merged["shards"]
        .as_array_mut()
        .unwrap()
        .push(json!(segments));
    Ok(())
}

pub fn publish(
    output: &Path,
    job: &Value,
    plan: &Execution,
    video: Option<(&Path, &Path)>,
) -> Result<()> {
    println!("Studio stage: aggregating");
    let spec = &job["experiment"];
    let layout = read(output.join("_partitions/manifest.json"))?;
    let owners = &layout["owners"];
    let mut groups = vec![Vec::new(); plan.ranks];
    for root in spec["simulate"].as_array().context("Missing cells")? {
        let id = root.as_str().context("Invalid cell ID")?;
        let rank = count(&owners[id])? as usize;
        groups
            .get_mut(rank)
            .context("Invalid owner")?
            .push(id.to_owned());
    }
    let probes: Vec<String> =
        serde_json::from_value(spec.get("branches").cloned().unwrap_or(json!([])))?;
    let stage = tempfile::tempdir_in(output)?;
    let dest = stage.path().join("long_protocol");
    fs::create_dir(&dest)?;
    let mut rec = Recordings::new(&output.join("ranks/rank0000/long_protocol/recordings.npz"))?;
    let mut summaries: Vec<Value> = vec![];
    let mut branches = BTreeMap::new();
    let mut geometry = Value::Null;
    let mut movie = Value::Null;
    let mut stimuli = vec![];
    for (rank, owned) in groups.iter_mut().enumerate() {
        owned.sort();
        let dir = output.join(format!("ranks/rank{rank:04}"));
        let folder = dir.join("long_protocol");
        let p = read(folder.join("summary.json"))?;
        ensure!(
            p["mpi_rank"] == rank
                && p["mpi_ranks"] == plan.ranks
                && p["threads"] == plan.threads_per_rank
                && p["neurons"] == owned.len()
                && p["all_recorded_voltages_and_final_compartment_voltages_finite"] == true,
            "Invalid rank {rank} summary"
        );
        if rank > 0 {
            for key in [
                "studio_model",
                "temperature_c",
                "dt_ms",
                "duration_ms",
                "v_init_mv",
                "conductance_us",
                "placement_seed",
            ] {
                ensure!(p[key] == summaries[0][key], "Inconsistent rank {key}");
            }
        }
        let events = rec.add(&folder, owned)?;
        ensure!(
            p["recorded_neuronal_spikes"] == events,
            "Spike count mismatch"
        );
        stimuli.extend(serde_json::from_value::<Vec<String>>(
            p["stimulus"]["cells"].clone(),
        )?);
        let local: Vec<_> = probes.iter().filter(|id| owners[*id] == rank).collect();
        if !local.is_empty() {
            let mut g = read(dir.join("branch_geometry.json"))?;
            ensure!(g["roots"] == json!(local), "Incorrect branch ownership");
            let rows = g["rows"].take();
            let rows = match rows {
                Value::Array(v) => v,
                _ => anyhow::bail!("Invalid branch rows"),
            };
            ensure!(
                p["branch_recording"]["segments"] == rows.len(),
                "Incorrect branch count"
            );
            let index = rec.add_branches(&folder, rows.len())?;
            let mut it = rows.into_iter().peekable();
            for id in local {
                let mut group = vec![];
                while it.peek().is_some_and(|row| row["root_id"] == *id) {
                    group.push(it.next().unwrap());
                }
                ensure!(!group.is_empty(), "Missing geometry for {id}");
                branches.insert(id, (index, group));
            }
            ensure!(it.next().is_none(), "Unexpected geometry");
            geometry = g;
        }
        if let Some((work, _)) = video {
            capture(work, rank, owned, count(&p["segments"])?, &mut movie)?;
        }
        summaries.push(p);
    }
    let mut summary = combine(&summaries, output)?;
    summary["execution"] = json!(plan);
    ensure!(
        summary["anatomical_contact_count"] == layout["contacts"]
            && summary["synaptic_receptor_objects"] == layout["contacts"],
        "Incorrect global contact count"
    );
    if !probes.is_empty() {
        let mut rows = vec![];
        for id in &probes {
            let (index, group) = branches.remove(id).context("Missing branch")?;
            rec.branch_rows(index, group.len());
            rows.extend(group);
        }
        let mut meta = summaries
            .iter()
            .find_map(|v| v.get("branch_recording"))
            .context("Missing branch metadata")?
            .clone();
        meta["segments"] = json!(rows.len());
        meta["samples"] = json!(rows.len() * rec.times.len());
        summary["branch_recording"] = meta;
        geometry["roots"] = json!(probes);
        geometry["rows"] = Value::Array(rows);
        let mut writer =
            std::io::BufWriter::new(File::create(stage.path().join("branch_geometry.json"))?);
        serde_json::to_writer(&mut writer, &geometry)?;
        std::io::Write::flush(&mut writer)?;
    }
    rec.save(&dest)?;
    let field_only = !spec["field_v_m"].is_null() && spec["stimulate"] == json!([]);
    let targets = if field_only {
        json!(rec.roots)
    } else {
        spec["stimulate"].clone()
    };
    let expected: Vec<String> = serde_json::from_value(targets.clone())?;
    ensure!(
        stimuli.len() == expected.len()
            && stimuli.iter().collect::<HashSet<_>>() == expected.iter().collect::<HashSet<_>>(),
        "Stimulus ownership mismatch"
    );
    summary["stimulus"]["cells"] = targets;
    fs::write(
        dest.join("summary.json"),
        serde_json::to_vec_pretty(&summary)?,
    )?;
    if let Some((work, renderer)) = video {
        movie["targets"] = if field_only {
            json!([])
        } else {
            spec["stimulate"].clone()
        };
        fs::write(work.join("capture.json"), serde_json::to_vec(&movie)?)?;
        println!("Studio stage: rendering");
        ensure!(
            Command::new(renderer)
                .arg(work)
                .arg(&dest)
                .arg(plan.total_cpus.to_string())
                .status()?
                .success(),
            "Distributed rendering failed"
        );
        let meta = read(dest.join("summary.json"))?;
        ensure!(
            fs::metadata(dest.join("propagation.mp4"))?.len() > 0
                && meta["propagation_video"]["frames"]
                    == movie["times"].as_array().context("Missing frames")?.len()
                && meta["propagation_video"]["compartments"] == summary["segments"],
            "Incomplete propagation video"
        );
    }
    if !probes.is_empty() {
        fs::rename(
            stage.path().join("branch_geometry.json"),
            output.join("branch_geometry.json"),
        )?;
    }
    fs::rename(dest, output.join("long_protocol"))?;
    Ok(())
}
