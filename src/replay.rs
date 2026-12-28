use super::*;
use neuronsim_studio::npz::{Array, round};
use std::{collections::BTreeSet, process::Command};
pub struct Recording {
    summary: V,
    ids: Vec<String>,
    t: Vec<f64>,
    v: Array,
    spikes: HashMap<String, Vec<f64>>,
    events: Vec<(f64, String)>,
    geometry: V,
    branches: Option<Array>,
}
impl Recording {
    fn load(folder: &Path) -> Result<Self> {
        let summary = read(folder.join("summary.json"))?;
        let path = folder.join("recordings.npz");
        let list = Command::new("unzip").arg("-Z1").arg(&path).output()?;
        if !list.status.success() {
            bail!("Unreadable recordings archive")
        }
        let names = std::str::from_utf8(&list.stdout)?;
        let has = |n: &str| names.lines().any(|p| p == n);
        let ids = Array::load(
            &path,
            if has("root_ids.npy") {
                "root_ids"
            } else {
                "cell_ids"
            },
        )?
        .ids()?;
        let t = Array::load(&path, "time_ms")?.vector()?;
        let v = Array::load(&path, "soma_mv")?;
        if t.is_empty() || v.shape != [ids.len(), t.len()] {
            bail!("Mismatched recording dimensions")
        }
        let spikes: HashMap<String, Vec<f64>> = if has("spike_root_ids.npy") {
            let roots = Array::load(&path, "spike_root_ids")?.ids()?;
            let times = Array::load(&path, "spike_times_ms")?.vector()?;
            if roots.len() != times.len() {
                bail!("Mismatched spike arrays")
            }
            let mut result = HashMap::<_, Vec<_>>::new();
            for (id, time) in roots.into_iter().zip(times) {
                result.entry(id).or_default().push(time)
            }
            result
        } else {
            serde_json::from_value(read(folder.join("soma_spikes.json"))?)?
        };
        let mut events: Vec<_> = spikes
            .iter()
            .flat_map(|(id, t)| t.iter().map(move |t| (*t, id.clone())))
            .collect();
        events.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        let path = folder.join("branch_recordings.npz");
        let (geometry, branches) = if path.is_file() {
            (
                read(
                    folder
                        .parent()
                        .context("missing parent")?
                        .join("branch_geometry.json"),
                )?,
                Some(Array::load(&path, "segment_mv")?),
            )
        } else {
            (json!({"roots":[],"rows":[]}), None)
        };
        if let Some(br) = &branches {
            let rows = geometry["rows"]
                .as_array()
                .context("invalid branch geometry")?;
            if br.shape != [rows.len(), t.len()] {
                bail!("Branch recordings and geometry disagree");
            }
        }
        Ok(Self {
            summary,
            ids,
            t,
            v,
            spikes,
            events,
            geometry,
            branches,
        })
    }
    // Reuse the unrounded NPZ data. Produce the next batch only when the client
    // reads it, without holding the replay cache lock or saving a second file.
    pub fn soma_csv(self: Arc<Self>) -> Body {
        let stream = futures_util::stream::try_unfold((self, 0), |(r, start)| async move {
            if start == r.t.len() {
                return Ok::<_, anyhow::Error>(None);
            }
            tokio::task::spawn_blocking(move || {
                let rows = (16_384 / (r.ids.len() + 1)).max(1);
                let end = (start + rows).min(r.t.len());
                let mut bytes = Vec::new();
                if start == 0 {
                    let mut header = csv::Writer::from_writer(&mut bytes);
                    header.write_field("time_ms")?;
                    for id in &r.ids {
                        header.write_field(format!("soma_{id}_mV"))?;
                    }
                    header.write_record(None::<&[u8]>)?;
                    header.flush()?;
                }
                for j in start..end {
                    write!(bytes, "{}", r.t[j])?;
                    for i in 0..r.ids.len() {
                        write!(bytes, ",{}", r.v.at(i, j)?)?;
                    }
                    writeln!(bytes)?;
                }
                Ok(Some((bytes, (r, end))))
            })
            .await?
        });
        Body::from_stream(stream)
    }

    fn response(&self, folder: &Path, op: &str, q: &Query) -> Result<V> {
        let root = q.get("cell").map(String::as_str).unwrap_or("");
        let rows = self.geometry["rows"]
            .as_array()
            .context("invalid geometry")?;
        match op {
            "overview" => {
                let step = self.events.len().div_ceil(35000).max(1);
                let counts: HashMap<_, _> = self
                    .ids
                    .iter()
                    .map(|id| (id, self.spikes.get(id).map(Vec::len).unwrap_or(0)))
                    .collect();
                let first: HashMap<_, _> = self
                    .spikes
                    .iter()
                    .filter_map(|(id, t)| Some((id, t.first()?)))
                    .collect();
                Ok(json!({
                    "ids": self.ids,
                    "soma_csv": true,
                    "duration": self.t.last(),
                    "samples": self.t.len(),
                    "stimulus": self.summary.get("stimulus").cloned().unwrap_or(json!({})),
                    "propagation_video": if folder.join("propagation.mp4").is_file(){&self.summary["propagation_video"]}else{&V::Null},
                    "counts": counts,
                    "first": first,
                    "events": self.events.iter().step_by(step).collect::<Vec<_>>(),
                    "events_decimated": step>1,
                    "branches": self.geometry["roots"],
                    "branch_segments": rows.len(),
                }))
            }
            "geometry" => Ok(json!(
                rows.iter()
                    .filter(
                        |r| q.get("branches").is_some_and(|v| v == "all") || r["root_id"] == root
                    )
                    .map(|r| &r["points_um"])
                    .collect::<Vec<_>>()
            )),
            "trace" => {
                let Some(row) = self.ids.iter().position(|id| id == root) else {
                    return Ok(json!({"recorded":false}));
                };
                let stride = if q.get("full").is_some_and(|v| v == "1") {
                    1
                } else {
                    (self.t.len() / 1600).max(1)
                };
                let mut indices = BTreeSet::from([0, self.t.len() - 1]);
                for begin in (0..self.t.len()).step_by(stride) {
                    let (mut lo, mut hi) = (begin, begin);
                    for i in begin + 1..(begin + stride).min(self.t.len()) {
                        let x = self.v.at(row, i)?;
                        if x < self.v.at(row, lo)? {
                            lo = i
                        }
                        if x > self.v.at(row, hi)? {
                            hi = i
                        }
                    }
                    indices.extend([lo, hi]);
                }
                Ok(json!({
                    "recorded": true,
                    "t": indices.iter().map(|&i|round(self.t[i],1e5)).collect::<Vec<_>>(),
                    "v": indices.iter().map(|&i|self.v.rounded(row,i,1e3)).collect::<Result<Vec<_>>>()?,
                    "spikes": self.spikes.get(root).cloned().unwrap_or_default(),
                }))
            }
            "frames" => {
                let parse = |k: &str, max: i64| -> Result<usize> {
                    let n = q
                        .get(k)
                        .map(|s| s.parse::<i64>())
                        .transpose()
                        .map_err(|_| ApiError(400, format!("Invalid {k}")))?;
                    Ok(n.unwrap_or(1).clamp(1, max) as usize)
                };
                let t = q
                    .get("t")
                    .map(|s| s.parse::<f64>())
                    .transpose()
                    .map_err(|_| ApiError(400, "Invalid time".into()))?
                    .unwrap_or(0.);
                let start = self.t.partition_point(|x| *x < t);
                let step = parse("step", 500)?;
                let indices = (0..parse("count", 100)?)
                    .map(|i| (start + i * step).min(self.t.len() - 1))
                    .collect::<Vec<_>>();
                let mut recent = vec![];
                for &i in &indices {
                    let t = self.t[i];
                    let a = self.events.partition_point(|e| e.0 < t - 1.);
                    let b = self.events.partition_point(|e| e.0 <= t + 1e-9);
                    let mut seen = HashSet::new();
                    recent.push(
                        self.events[a..b]
                            .iter()
                            .filter_map(|e| seen.insert(&e.1).then_some(&e.1))
                            .collect::<Vec<_>>(),
                    )
                }
                let frames = |array: &Array, rows: &[usize]| {
                    indices
                        .iter()
                        .map(|&i| {
                            rows.iter()
                                .map(|&r| array.rounded(r, i, 100.))
                                .collect::<Result<Vec<_>>>()
                        })
                        .collect::<Result<Vec<_>>>()
                };
                let mut result = json!({
                    "times": indices.iter().map(|&i|round(self.t[i],1e5)).collect::<Vec<_>>(),
                    "soma": frames(&self.v,&(0..self.ids.len()).collect::<Vec<_>>())?,
                    "recent_spikes": recent,
                });
                if let Some(br) = &self.branches
                    && q.get("branches").is_some_and(|v| v == "all")
                {
                    result["branch"] = json!(frames(br, &(0..rows.len()).collect::<Vec<_>>())?);
                } else if let Some(br) = &self.branches
                    && strings(&self.geometry["roots"]).any(|r| r == root)
                {
                    result["branch"] = json!(frames(
                        br,
                        &rows
                            .iter()
                            .enumerate()
                            .filter_map(|(i, r)| (r["root_id"] == root).then_some(i))
                            .collect::<Vec<_>>()
                    )?)
                }
                Ok(result)
            }
            _ => missing("Resource unavailable"),
        }
    }
}
impl App {
    pub fn replay(&self, folder: PathBuf, op: &str, q: &Query) -> Result<Reply> {
        let mut cache = self.recordings.lock().unwrap();
        let r = if let Some(i) = cache.iter().position(|(p, _)| p == &folder) {
            cache.remove(i).unwrap().1
        } else {
            if cache.len() >= 2 {
                cache.pop_back();
            }
            Arc::new(Recording::load(&folder)?)
        };
        cache.push_front((folder.clone(), r.clone()));
        drop(cache);
        if op == "soma_voltage.csv" {
            return Ok(Reply::SomaCsv(r));
        }
        ok(r.response(&folder, op, q)?)
    }
}
