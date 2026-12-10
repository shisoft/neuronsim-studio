use super::*;
use flate2::read::MultiGzDecoder;
use indexmap::IndexMap;
use once_cell::sync::OnceCell;
use rusqlite::{Connection, OpenFlags};
use std::{
    collections::BTreeSet,
    io::{BufRead, BufReader, Read},
};

pub type Cells = IndexMap<String, V>;
type Partners = HashMap<String, IndexMap<String, u64>>;
type Degrees = HashMap<String, (u64, u64)>;
type Locations = HashMap<String, [Vec<[f64; 3]>; 2]>;
pub struct Dataset {
    pub path: PathBuf,
    pub swc: PathBuf,
    pub minnie: bool,
    pub contacts: PathBuf,
    pub cells: Cells,
    index: Option<PathBuf>,
    edges: OnceCell<(Partners, Partners)>,
    degrees: OnceCell<Degrees>,
    outlines: Mutex<IndexMap<String, V>>,
    locations: OnceCell<Option<Locations>>,
}
pub fn csv_rows(
    path: &Path,
    mut each: impl FnMut(HashMap<String, String>) -> Result<()>,
) -> Result<()> {
    for row in csv::Reader::from_path(path)?.deserialize() {
        each(row?)?
    }
    Ok(())
}
struct Point {
    id: i64,
    kind: i64,
    p: [f64; 3],
    radius: f64,
    parent: i64,
}
fn points(path: &Path) -> Result<Vec<Point>> {
    let mut result = vec![];
    for line in BufReader::new(fs::File::open(path)?).lines() {
        let line = line?;
        let fields = line
            .split('#')
            .next()
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>();
        if fields.is_empty() {
            continue;
        }
        if fields.len() < 7 {
            bail!("Incomplete SWC row")
        }
        result.push(Point {
            id: fields[0].parse()?,
            kind: fields[1].parse()?,
            p: [fields[2].parse()?, fields[3].parse()?, fields[4].parse()?],
            radius: fields[5].parse()?,
            parent: fields[6].parse()?,
        });
    }
    Ok(result)
}
fn sorted_files(path: &Path, ext: &str) -> Result<Vec<PathBuf>> {
    let mut out = vec![];
    for entry in fs::read_dir(path)? {
        let p = entry?.path();
        if p.extension().is_some_and(|v| v == ext) {
            out.push(p)
        }
    }
    out.sort();
    Ok(out)
}
impl Dataset {
    pub fn load(entry: &V) -> Result<Self> {
        let path = PathBuf::from(s(&entry["path"]));
        let kind = s(&entry["kind"]);
        let minnie = kind == "minnie";
        let swc = path.join(match kind {
            "minnie" => "reconstructions/swc",
            "cortical-archive" => "swc",
            _ => "SWC_L23",
        });
        let contacts = path.join(if kind == "cortical-archive" {
            "contacts.csv"
        } else {
            "L23_all.csv"
        });
        let mut cells = Cells::new();
        if minnie {
            csv_rows(&path.join("column/nodes.csv"), |r| {
                let id = r.get("root_id").context("missing root_id")?;
                let position = ["x_um", "y_um", "z_um"].map(|k| {
                    r.get(k)
                        .context("missing coordinate")
                        .and_then(|v| Ok(v.parse::<f64>()?))
                });
                let [x, y, z] = position;
                cells.insert(
                    id.clone(),
                    json!({
                        "id": id,
                        "type": r.get("manual_cell_type").context("missing cell type")?,
                        "ei": r.get("ei_class").context("missing polarity")?,
                        "position": [x?,y?,z?],
                        "eligible": true,
                    }),
                );
                Ok(())
            })?
        } else {
            let mut labels = HashMap::new();
            if kind == "cortical-archive" {
                csv_rows(&path.join("cells.csv"), |r| {
                    labels.insert(
                        r.get("root_id").context("missing root_id")?.clone(),
                        (
                            r.get("cell_type").context("missing type")?.clone(),
                            r.get("ei_class").context("missing polarity")?.clone(),
                        ),
                    );
                    Ok(())
                })?
            }
            for file in sorted_files(&swc, "swc")? {
                let id = file
                    .file_stem()
                    .context("missing id")?
                    .to_string_lossy()
                    .into_owned();
                let rows = points(&file)?;
                let soma = rows.iter().find(|p| p.kind == 1).context("missing soma")?;
                let default = ("L2/3".into(), String::new());
                let (kind, ei) = if kind == "cortical-archive" {
                    labels.get(&id).context("missing cell label")?
                } else {
                    &default
                };
                cells.insert(
                    id.clone(),
                    json!({
                        "id": id,
                        "type": kind,
                        "ei": ei,
                        "position": soma.p,
                        "eligible": rows.iter().all(|p|p.radius>0.),
                    }),
                );
            }
        }
        if cells
            .keys()
            .any(|k| k.is_empty() || k.len() > 20 || !k.bytes().all(|b| b.is_ascii_digit()))
        {
            bail!("Expected numeric neuron root IDs")
        }
        let index = path.join(".studio-index/dataset.sqlite3");
        let index = if minnie && index.is_file() {
            let p = index.canonicalize()?;
            if !p.starts_with(path.canonicalize()?) {
                bail!("Index outside dataset")
            }
            Some(p)
        } else {
            None
        };
        Ok(Self {
            path,
            swc,
            minnie,
            contacts,
            cells,
            index,
            edges: Default::default(),
            degrees: Default::default(),
            outlines: Default::default(),
            locations: Default::default(),
        })
    }
    fn db(&self) -> Result<Connection> {
        let path = self.index.as_ref().context("missing index")?;
        let mut uri = url::Url::from_file_path(path)
            .map_err(|_| anyhow::anyhow!("Invalid SQLite index path"))?;
        uri.set_query(Some("mode=ro&immutable=1"));
        Ok(Connection::open_with_flags(
            uri.as_str(),
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?)
    }
    fn edges(&self) -> Result<&(Partners, Partners)> {
        self.edges.get_or_try_init(|| {
            let mut incoming = Partners::new();
            let mut outgoing = Partners::new();
            let path = if self.minnie {
                self.path.join("column/edges.csv")
            } else {
                self.contacts.clone()
            };
            csv_rows(&path, |r| {
                let pre = r.get("pre_pt_root_id").context("missing pre")?;
                let post = r.get("post_pt_root_id").context("missing post")?;
                if self.cells.contains_key(pre) && self.cells.contains_key(post) {
                    let n = r
                        .get("n_syn")
                        .map(|x| x.parse::<u64>())
                        .transpose()?
                        .unwrap_or(1);
                    *incoming
                        .entry(post.clone())
                        .or_default()
                        .entry(pre.clone())
                        .or_default() += n;
                    *outgoing
                        .entry(pre.clone())
                        .or_default()
                        .entry(post.clone())
                        .or_default() += n;
                }
                Ok(())
            })?;
            Ok((incoming, outgoing))
        })
    }
    fn degrees(&self) -> Result<&Degrees> {
        self.degrees.get_or_try_init(|| {
        let mut totals = Degrees::new();
        if self.index.is_some() {
            let db = self.db()?;
            let prepared: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE name='degrees')",
                [],
                |r| r.get(0),
            )?;
            if prepared {
                let mut q=db.prepare("SELECT c.root_id,d.incoming,d.outgoing FROM degrees d JOIN cells c USING(cell_key)")?;
                for row in q.query_map([], |r| Ok((r.get(0)?, (r.get(1)?, r.get(2)?))))? {
                    let (id, pair) = row?;
                    totals.insert(id, pair);
                }
            } else {
                for (i, side) in ["post", "pre"].iter().enumerate() {
                    let mut q=db.prepare(&format!("SELECT c.root_id,SUM(e.n_syn) FROM edges e JOIN cells c ON c.cell_key=e.{side}_key GROUP BY c.cell_key"))?;
                    for row in
                        q.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?)))?
                    {
                        let (id, n) = row?;
                        let pair = totals.entry(id).or_default();
                        if i == 0 { pair.0 = n } else { pair.1 = n }
                    }
                }
            }
        } else {
            let (incoming, outgoing) = self.edges()?;
            for (id, v) in incoming {
                totals.entry(id.clone()).or_default().0 = v.values().sum()
            }
            for (id, v) in outgoing {
                totals.entry(id.clone()).or_default().1 = v.values().sum()
            }
        }
        Ok(totals)
        })
    }
    pub fn topology(&self, ids: &V) -> Result<V> {
        let roots: HashSet<_> = strings(ids).collect();
        let degrees = self.degrees()?;
        let incoming: u64 = roots
            .iter()
            .filter_map(|k| degrees.get(*k))
            .map(|p| p.0)
            .sum();
        let outgoing: u64 = roots
            .iter()
            .filter_map(|k| degrees.get(*k))
            .map(|p| p.1)
            .sum();
        let retained = if roots.len() == self.cells.len() {
            outgoing
        } else if self.index.is_some() {
            let db = self.db()?;
            db.execute_batch("CREATE TEMP TABLE selected(cell_key INTEGER PRIMARY KEY)")?;
            {
                let mut q =
                    db.prepare("INSERT INTO selected SELECT cell_key FROM cells WHERE root_id=?")?;
                for root in &roots {
                    q.execute([root])?;
                }
            }
            db.query_row("SELECT coalesce(sum(n_syn),0) FROM selected s CROSS JOIN edges e ON e.pre_key=s.cell_key WHERE e.post_key IN (SELECT cell_key FROM selected)",[],|r|r.get(0))?
        } else {
            let (_, edges) = self.edges()?;
            roots
                .iter()
                .filter_map(|k| edges.get(*k))
                .flat_map(|v| v.iter())
                .filter(|(peer, _)| roots.contains(peer.as_str()))
                .map(|(_, n)| n)
                .sum()
        };
        Ok(
            json!({"retained":retained,"incoming_cut":incoming-retained,"outgoing_cut":outgoing-retained}),
        )
    }
    pub fn verify(&self) -> Result<()> {
        if self.index.is_some() {
            let db = self.db()?;
            let version: i32 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
            if version != 1 {
                bail!("Unsupported dataset index format")
            }
            let mut q = db.prepare("SELECT root_id FROM cells")?;
            let ids = q
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<HashSet<_>>>()?;
            if ids.len() != self.cells.len() || ids.iter().any(|id| !self.cells.contains_key(id)) {
                bail!("Index cell IDs differ")
            }
            let summary = read(self.path.join("column/summary.json"))?;
            let (pairs, n): (u64, u64) = db.query_row(
                "SELECT count(*),coalesce(sum(n_syn),0) FROM edges",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?;
            if summary["internal_directed_pairs"] != pairs
                || summary["internal_anatomical_synapses"] != n
            {
                bail!("Index connectivity totals differ")
            }
        } else {
            self.edges()?;
        }
        Ok(())
    }
    fn inspect(&self, id: &str) -> Result<V> {
        let rows = points(&self.swc.join(format!("{id}.swc")))?;
        let indices: HashMap<_, _> = rows
            .iter()
            .enumerate()
            .map(|(i, p)| (p.id, i as i64))
            .collect();
        let partners = |incoming: bool| -> Result<Vec<V>> {
            let pairs: Vec<(String, u64)> = if self.index.is_some() {
                let (side, peer) = if incoming {
                    ("post", "pre")
                } else {
                    ("pre", "post")
                };
                let db = self.db()?;
                let mut q=db.prepare(&format!("SELECT p.root_id,e.n_syn FROM edges e JOIN cells p ON p.cell_key=e.{peer}_key WHERE e.{side}_key=(SELECT cell_key FROM cells WHERE root_id=?) ORDER BY e.n_syn DESC,p.root_id LIMIT 75"))?;
                q.query_map([id], |r| Ok((r.get(0)?, r.get(1)?)))?
                    .collect::<rusqlite::Result<_>>()?
            } else {
                let edges = self.edges()?;
                let map = if incoming { &edges.0 } else { &edges.1 };
                let mut pairs: Vec<_> = map
                    .get(id)
                    .into_iter()
                    .flatten()
                    .map(|(k, n)| (k.clone(), *n))
                    .collect();
                pairs.sort_by_key(|p| std::cmp::Reverse(p.1));
                pairs.truncate(75);
                pairs
            };
            Ok(pairs
                .into_iter()
                .map(|(k, n)| json!({"id":k,"count":n,"type":self.cells[&k]["type"]}))
                .collect())
        };
        Ok(overlay(
            self.cells[id].clone(),
            &json!({
                "points": rows.iter().map(|p|p.p).collect::<Vec<_>>(),
                "types": rows.iter().map(|p|p.kind).collect::<Vec<_>>(),
                "parents": rows.iter().map(|p|indices.get(&p.parent).copied().unwrap_or(-1)).collect::<Vec<_>>(),
                "incoming": partners(true)?,
                "outgoing": partners(false)?,
            }),
        ))
    }
    fn outline(&self, id: &str) -> Result<V> {
        if !self.cells.contains_key(id) {
            return missing("Unknown cell");
        }
        let path = self.swc.join(format!("{id}.swc"));
        if !path.is_file() {
            return Ok(json!([]));
        }
        if let Some(points) = self.outlines.lock().unwrap().get(id) {
            return Ok(points.clone());
        }
        let rows = points(&path)?;
        if rows.len() < 2 {
            return Ok(json!([]));
        }
        let index: HashMap<_, _> = rows.iter().map(|p| (p.id, p)).collect();
        let mut tips = BTreeSet::new();
        for dir in [
            [1., 0., 0.],
            [0., 1., 0.],
            [0., 0., 1.],
            [1., 1., 1.],
            [1., 1., -1.],
            [1., -1., 1.],
            [-1., 1., 1.],
        ] {
            let project = |p: &Point| p.p[0] * dir[0] + p.p[1] * dir[1] + p.p[2] * dir[2];
            let mut lo = &rows[0];
            let mut hi = lo;
            for p in &rows {
                if project(p) < project(lo) {
                    lo = p
                }
                if project(p) > project(hi) {
                    hi = p
                }
            }
            tips.extend([lo.id, hi.id]);
        }
        let mut paths = vec![];
        for mut tip in tips {
            let mut seen = HashSet::new();
            let mut chain: Vec<[f64; 3]> = vec![];
            let mut lengths = vec![];
            let mut length = 0.;
            while let Some(p) = index.get(&tip) {
                if !seen.insert(tip) {
                    break;
                }
                if let Some(prev) = chain.last() {
                    length += (0..3)
                        .map(|i| (prev[i] - p.p[i]).powi(2))
                        .sum::<f64>()
                        .sqrt()
                }
                lengths.push(length);
                chain.push(p.p);
                tip = p.parent;
            }
            let count = chain.len().min(24);
            if count < 2 {
                continue;
            }
            let indices = (0..count)
                .map(|i| lengths.partition_point(|v| *v < length * (i as f64 / (count - 1) as f64)))
                .collect::<BTreeSet<_>>();
            if indices.len() > 1 {
                paths.push(
                    indices
                        .into_iter()
                        .map(|i| chain[i].map(|p| (p * 100.).round_ties_even() / 100.))
                        .collect::<Vec<_>>(),
                );
            }
        }
        let value = json!(paths);
        let mut cache = self.outlines.lock().unwrap();
        if cache.len() >= 4096 {
            cache.shift_remove_index(0);
        }
        cache.insert(id.to_owned(), value.clone());
        Ok(value)
    }
    fn locations(&self) -> Result<Option<Locations>> {
        let path = if self.minnie {
            self.path.join("column/synapses.csv.gz")
        } else {
            self.contacts.clone()
        };
        if !path.is_file() {
            return Ok(None);
        }
        let file = fs::File::open(path)?;
        let reader: Box<dyn Read> = if self.minnie {
            Box::new(MultiGzDecoder::new(file))
        } else {
            Box::new(file)
        };
        let mut csv = csv::Reader::from_reader(reader);
        let header = csv.headers()?;
        let mut indices = vec![];
        for side in ["pre", "post"] {
            for suffix in ["root_id", "position_x", "position_y", "position_z"] {
                let field = format!("{side}_pt_{suffix}");
                let Some(i) = header.iter().position(|s| s == field) else {
                    return Ok(None);
                };
                indices.push(i);
            }
        }
        let mut locations = Locations::new();
        for row in csv.records() {
            let r = row?;
            if !self.cells.contains_key(&r[indices[0]]) || !self.cells.contains_key(&r[indices[4]])
            {
                continue;
            }
            for (side, c) in indices.chunks(4).enumerate() {
                let mut p = [0.; 3];
                for i in 0..3 {
                    p[i] = r[c[i + 1]].parse::<f64>().unwrap_or(f64::NAN) / 1000.;
                }
                if p.iter().all(|v| v.is_finite()) {
                    locations.entry(r[c[0]].into()).or_default()[side].push(p)
                }
            }
        }
        Ok(Some(locations))
    }
}
impl App {
    pub fn dataset(&self, key: &str) -> Result<Arc<Dataset>> {
        let mut cache = self.datasets.lock().unwrap();
        if let Some(v) = cache.get(key) {
            return Ok(v.clone());
        }
        let entry = self.catalog.lock().unwrap()["datasets"][key].clone();
        if entry.is_null() {
            return missing("Unknown dataset");
        }
        let data = Arc::new(Dataset::load(&entry)?);
        cache.insert(key.into(), data.clone());
        Ok(data)
    }
    pub fn dataset_route(&self, key: &str, tail: &[&str], q: &Query) -> Result<Reply> {
        let d = self.dataset(key)?;
        match tail {
            [] => {
                let totals = d.degrees()?;
                let cells = d
                    .cells
                    .iter()
                    .map(|(id, c)| {
                        let (i, o) = totals.get(id).copied().unwrap_or_default();
                        overlay(c.clone(), &json!({"incoming":i,"outgoing":o}))
                    })
                    .collect::<Vec<_>>();
                let cat = self.catalog.lock().unwrap();
                let e = &cat["datasets"][key];
                ok(json!({
                    "id": key,
                    "kind": e["kind"],
                    "revision": e["revision"],
                    "name": e["name"],
                    "cells": cells,
                }))
            }
            ["skeleton-outlines"] => {
                let ids = q
                    .get("ids")
                    .map(String::as_str)
                    .unwrap_or("")
                    .split(',')
                    .collect::<Vec<_>>();
                if ids.len() > 32 {
                    return bad("At most 32 skeleton outlines per request");
                }
                ok(json!(
                    ids.into_iter()
                        .map(|id| d.outline(id))
                        .collect::<Result<Vec<_>>>()?
                ))
            }
            [id] if d.cells.contains_key(*id) => ok(d.inspect(id)?),
            [id, "swc"] if d.cells.contains_key(*id) => {
                Ok(Reply::File(d.swc.join(format!("{id}.swc")), true))
            }
            [id, "synapses"] if d.cells.contains_key(*id) => {
                let locations = d.locations.get_or_try_init(|| d.locations())?;
                let empty = Default::default();
                let p = locations
                    .as_ref()
                    .and_then(|m| m.get(*id))
                    .unwrap_or(&empty);
                ok(json!({"available":locations.is_some(),"pre":p[0],"post":p[1]}))
            }
            _ => missing("Resource unavailable"),
        }
    }
}
