//! Partition a verified Minnie selection. Preserve the serial contact RNG stream.
use anyhow::{ensure, Context, Result};
use csv::{Reader, Writer};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::Path,
};

pub fn split(
    output: &Path,
    data: &Path,
    ranks: usize,
    threads: usize,
    target: Option<u64>,
) -> Result<()> {
    let inputs = output.join("_inputs");
    let mut nodes = BTreeMap::new();
    for row in
        Reader::from_path(inputs.join("nodes.csv"))?.deserialize::<BTreeMap<String, String>>()
    {
        let row = row?;
        let id = row.get("root_id").context("Missing root ID")?.clone();
        ensure!(nodes.insert(id, row).is_none(), "Duplicate root");
    }
    ensure!(
        ranks > 0 && threads > 0 && ranks <= nodes.len() / threads,
        "Insufficient cells"
    );
    let morph = data.join("reconstructions");
    let mut geometry: Value =
        serde_json::from_reader(fs::File::open(morph.join("manifest.json"))?)?;
    let mut records = BTreeMap::new();
    for record in geometry["records"]
        .as_array_mut()
        .context("Missing reconstructions")?
        .drain(..)
    {
        let id = record["root_id"]
            .as_str()
            .context("Missing reconstruction ID")?;
        if nodes.contains_key(id) {
            ensure!(
                records.insert(id.to_owned(), record).is_none(),
                "Duplicate reconstruction"
            );
        }
    }
    ensure!(records.len() == nodes.len(), "Missing reconstruction");
    let mut costs = BTreeMap::new();
    for (id, record) in &records {
        // Skeleton vertices proxy for cable complexity when no target is set.
        costs.insert(
            id.clone(),
            target.or(record["nodes"].as_u64()).unwrap_or(1).max(1),
        );
    }
    let path = inputs.join("edges.csv");
    let mut edges = Reader::from_path(&path)?;
    let mut header = edges.headers()?.clone();
    let col = |key| {
        header
            .iter()
            .position(|s| s == key)
            .context("Missing edge column")
    };
    let (pre, post, count) = (
        col("pre_pt_root_id")?,
        col("post_pt_root_id")?,
        col("n_syn")?,
    );
    header.push_field("global_contact_offset");
    for row in edges.records() {
        let row = row?;
        let n = row[count].parse::<u64>()?;
        ensure!(
            n > 0 && nodes.contains_key(&row[pre]),
            "Invalid contact or source"
        );
        let cost = costs.get_mut(&row[post]).context("Unknown destination")?;
        *cost = cost.checked_add(n).context("Cost overflow")?;
    }
    let mut work: Vec<_> = costs.into_iter().collect();
    work.sort_by_key(|(_, cost)| std::cmp::Reverse(*cost));
    let mut loads = vec![0u128; ranks];
    let mut local = vec![BTreeSet::new(); ranks];
    let mut owners = BTreeMap::new();
    for (id, cost) in work {
        // Fill all native thread slots before assigning extra cells.
        let rank = (0..ranks)
            .min_by_key(|&r| (local[r].len() >= threads, loads[r], r))
            .unwrap();
        loads[rank] += u128::from(cost);
        local[rank].insert(id.clone());
        owners.insert(id, rank);
    }
    let stage = tempfile::tempdir_in(output)?;
    let folder = |rank| stage.path().join(format!("rank{rank:04}"));
    let mut writers = Vec::new();
    for rank in 0..ranks {
        fs::create_dir(folder(rank))?;
        let mut w = Writer::from_path(folder(rank).join("edges.csv"))?;
        w.write_record(&header)?;
        writers.push(w);
    }
    let mut needed = local.clone();
    let mut contacts = vec![0u64; ranks];
    let mut offset = 0u64;
    for row in Reader::from_path(path)?.records() {
        let mut row = row?;
        let rank = owners[&row[post]];
        needed[rank].insert(row[pre].to_owned());
        row.push_field(&offset.to_string());
        writers[rank].write_record(&row)?;
        let n = row[count].parse::<u64>()?;
        offset = offset.checked_add(n).context("Contact count overflow")?;
        contacts[rank] += n;
    }
    let gids: BTreeMap<_, _> = nodes.keys().enumerate().map(|(i, id)| (id, i)).collect();
    for (rank, mut writer) in writers.into_iter().enumerate() {
        writer.flush()?;
        let dir = folder(rank);
        let mut w = Writer::from_path(dir.join("nodes.csv"))?;
        let first = &nodes[local[rank].first().unwrap()];
        w.write_record(first.keys())?;
        let mut shard = Vec::new();
        for id in &local[rank] {
            w.write_record(nodes[id].values())?;
            shard.push(records.remove(id).unwrap());
        }
        w.flush()?;
        geometry["records"] = Value::Array(shard);
        fs::write(dir.join("manifest.json"), serde_json::to_vec(&geometry)?)?;
        let lookup: BTreeMap<_, _> = needed[rank].iter().map(|id| (id, &nodes[id])).collect();
        fs::write(
            dir.join("summary.json"),
            serde_json::to_vec(&json!({
                "contacts":contacts[rank], "lookup":lookup, "estimated_load":loads[rank]
            }))?,
        )?;
    }
    fs::write(
        stage.path().join("manifest.json"),
        serde_json::to_vec(&json!({
            "ranks":ranks,"threads_per_rank":threads,"gids":gids,"owners":owners,"contacts":offset
        }))?,
    )?;
    fs::rename(stage.path(), output.join("_partitions"))?;
    Ok(())
}
