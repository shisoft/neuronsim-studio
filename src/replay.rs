use super::*;
use std::{collections::BTreeSet, process::Command};
struct Array {
    shape: Vec<usize>,
    bytes: Vec<u8>,
    offset: usize,
    kind: u8,
    width: usize,
    big: bool,
    fortran: bool,
}
impl Array {
    fn load(path: &Path, name: &str) -> Result<Self> {
        // unzip handles ZIP64 and the compressed and stored variants of NumPy archives.
        let out = Command::new("unzip")
            .arg("-p")
            .arg(path)
            .arg(format!("{name}.npy"))
            .output()?;
        if !out.status.success() {
            bail!("Missing {name} in {}", path.display())
        }
        let b = out.stdout;
        if b.get(..6) != Some(b"\x93NUMPY") {
            bail!("Invalid NumPy header")
        }
        let version = b.get(6).context("Short NumPy header")?;
        let (start, len) = match version {
            1 => (
                10,
                u16::from_le_bytes(b.get(8..10).context("short header")?.try_into()?) as usize,
            ),
            2 | 3 => (
                12,
                u32::from_le_bytes(b.get(8..12).context("short header")?.try_into()?) as usize,
            ),
            _ => bail!("Unsupported NumPy format"),
        };
        let offset = start + len;
        let header = std::str::from_utf8(b.get(start..offset).context("short header")?)?;
        let field = |name: &str| -> Result<&str> {
            Ok(header
                .split_once(&format!("'{name}'"))
                .context("missing NumPy field")?
                .1
                .trim_start()
                .strip_prefix(':')
                .context("invalid header")?
                .trim_start())
        };
        let desc = field("descr")?
            .trim_start_matches('\'')
            .split('\'')
            .next()
            .context("missing dtype")?
            .as_bytes();
        let kind = *desc.get(1).context("missing dtype")?;
        let mut width = std::str::from_utf8(&desc[2..])?.parse::<usize>()?;
        if kind == b'U' {
            width = width.checked_mul(4).context("overflow")?
        }
        let shape = field("shape")?
            .strip_prefix('(')
            .context("invalid shape")?
            .split(')')
            .next()
            .unwrap_or("")
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::parse)
            .collect::<Result<Vec<usize>, _>>()?;
        let size = shape
            .iter()
            .try_fold(width, |a, &b| a.checked_mul(b))
            .context("array too large")?;
        if b.len() - offset != size {
            bail!("Wrong array length")
        }
        let big = desc[0] == b'>';
        let fortran = field("fortran_order")?.starts_with("True");
        Ok(Self {
            shape,
            bytes: b,
            offset,
            kind,
            width,
            big,
            fortran,
        })
    }
    fn raw(&self, i: usize) -> &[u8] {
        let off = self.offset + i * self.width;
        &self.bytes[off..off + self.width]
    }
    fn uint(&self, b: &[u8]) -> u64 {
        if self.big {
            b.iter().fold(0, |v, &b| (v << 8) | u64::from(b))
        } else {
            b.iter().rev().fold(0, |v, &b| (v << 8) | u64::from(b))
        }
    }
    fn number(&self, i: usize) -> Result<f64> {
        let n = self.uint(self.raw(i));
        Ok(match (self.kind, self.width) {
            (b'f', 8) => f64::from_bits(n),
            (b'f', 4) => f32::from_bits(n as u32) as f64,
            (b'u', 1 | 2 | 4 | 8) => n as f64,
            (b'i', w @ (1 | 2 | 4 | 8)) => (((n << (64 - w * 8)) as i64) >> (64 - w * 8)) as f64,
            _ => bail!("Unsupported numeric dtype"),
        })
    }
    fn ids(&self) -> Result<Vec<String>> {
        if self.shape.len() != 1 {
            bail!("Expected vector of IDs")
        }
        (0..self.shape[0])
            .map(|i| {
                let raw = self.raw(i);
                Ok(match self.kind {
                    b'U' => raw
                        .as_chunks::<4>()
                        .0
                        .iter()
                        .map(|c| self.uint(c) as u32)
                        .take_while(|c| *c != 0)
                        .map(|c| char::from_u32(c).context("Invalid Unicode ID"))
                        .collect::<Result<String>>()?,
                    b'S' => std::str::from_utf8(raw)?.trim_end_matches('\0').into(),
                    b'u' => self.uint(raw).to_string(),
                    b'i' => {
                        if !matches!(self.width, 1 | 2 | 4 | 8) {
                            bail!("Unsupported integer dtype")
                        }
                        let shift = 64 - self.width * 8;
                        (((self.uint(raw) << shift) as i64) >> shift).to_string()
                    }
                    _ => bail!("Unsupported ID dtype"),
                })
            })
            .collect()
    }
    fn vector(&self) -> Result<Vec<f64>> {
        if self.shape.len() != 1 {
            bail!("Expected vector")
        }
        (0..self.shape[0]).map(|i| self.number(i)).collect()
    }
    fn at(&self, row: usize, col: usize) -> Result<f64> {
        if self.shape.len() != 2 || row >= self.shape[0] || col >= self.shape[1] {
            bail!("Invalid recording shape")
        }
        self.number(if self.fortran {
            col * self.shape[0] + row
        } else {
            row * self.shape[1] + col
        })
    }
    fn rounded(&self, row: usize, col: usize, scale: f64) -> Result<f64> {
        let x = self.at(row, col)?;
        Ok(if self.kind == b'f' && self.width == 4 {
            (((x as f32) * (scale as f32)).round_ties_even() / (scale as f32)) as f64
        } else {
            round(x, scale)
        })
    }
}
fn round(x: f64, scale: f64) -> f64 {
    (x * scale).round_ties_even() / scale
}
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
                    "duration": self.t.last(),
                    "samples": self.t.len(),
                    "stimulus": self.summary.get("stimulus").cloned().unwrap_or(json!({})),
                    "propagation_video": if folder.join("propagation.mp4").is_file(){&self.summary["propagation_video"]}else{&V::Null},
                    "counts": counts,
                    "first": first,
                    "events": self.events.iter().step_by(step).collect::<Vec<_>>(),
                    "events_decimated": step>1,
                    "branches": self.geometry["roots"],
                }))
            }
            "geometry" => Ok(json!(
                rows.iter()
                    .filter(|r| r["root_id"] == root)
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
        ok(r.response(&folder, op, q)?)
    }
}
