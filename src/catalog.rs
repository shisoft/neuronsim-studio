use super::*;
use std::sync::LazyLock;
pub static SCHEMA: LazyLock<V> =
    LazyLock::new(|| serde_json::from_str(include_str!("model_catalog.json")).unwrap());
pub fn point(k: &str) -> bool {
    matches!(k, "hh" | "lif")
}
const POINT_ENTRY: &str = "studio/point_models.py";
const MORPH_ENTRY: &str = "studio/morphology_model.py";

pub fn settings(root: &Path) -> Result<V> {
    if let Some(path) = std::env::var_os("NEURONSIM_STUDIO_CONFIG") {
        return read(path);
    }
    let engine = root
        .parent()
        .context("missing workspace")?
        .join("NeuronSim");
    let out = engine.join("outputs");
    let minnie = out.join("NeuronSim-minnie-column.WCVsAeuu");
    let custom = out.join("mech-20261122");
    let l23 = PathBuf::from(std::env::var_os("HOME").context("missing home")?)
        .join("Downloads/neuron_10-26-2026-20261027T002512Z-1-001/neuron_10-26-2026");
    Ok(json!({
        "engine": engine,
        "model_runtimes":{"downloaded":{"entrypoint":MORPH_ENTRY,"profile":custom.join("rerun.py")}},
        "state": root.join("outputs/studio"),
        "data": {"minnie":minnie.join("data"),"l23":l23},
        "reference_runs": {"minnie-published":minnie.join("outputs/aberra241165_ei96_1s/long_protocol"),"minnie-downloaded":custom.join("genoa/minnie/long_protocol"),"l23-published":out.join("NeuronSim-l23-current.9iguVDCM/outputs/parallel32_1s"),"l23-downloaded":custom.join("genoa/l23")},
        "scheduler": "local",
    }))
}
pub fn init(config: &V, state: &Path) -> Result<(V, V)> {
    let mut cat = json!({"datasets":{},"models":{}});
    let mut runtimes = json!({});
    let kinds = &SCHEMA["kinds"];
    let names = &SCHEMA["names"];
    for (k, path) in config["data"].as_object().context("missing data")? {
        if kinds[k].is_null() {
            bail!("Unknown dataset kind {k}")
        }
        let p = std::path::absolute(s(path))?;
        let mut revision = kinds[k][1].clone();
        if k == "minnie"
            && let Ok(summary) = read(p.join("column/summary.json"))
            && let Some(version) = summary["materialization_version"].as_u64()
        {
            revision = json!(format!("MICrONS materialization v{version}"));
        }
        cat["datasets"][k] = json!({
            "id": k,
            "kind": k,
            "path": p,
            "name": kinds[k][0],
            "revision": revision,
            "notes": "",
            "archived": false,
        });
    }
    for k in [
        "published",
        "downloaded",
        "hh",
        "lif",
        "hh-multicompartment",
    ] {
        if k == "downloaded"
            && config["custom_launcher"].is_null()
            && config["model_runtimes"][k].is_null()
        {
            continue;
        }
        runtimes[k] =
            json!({"name":names[k],"entrypoint":if point(k) { POINT_ENTRY } else { MORPH_ENTRY }});
        if k == "downloaded" {
            runtimes[k]["profile"] = config["custom_launcher"].clone();
        }
        let revision = match k {
            "published" => "241165",
            "hh" => "Classic",
            "lif" => "Classic · NEURON",
            "hh-multicompartment" => "Classic · SWC",
            _ => "Host installation",
        };
        let notes = if point(k) {
            format!(
                "Single-compartment baseline · {}",
                s(&SCHEMA["builtins"][k]["solver"])
            )
        } else if k == "hh-multicompartment" {
            "Uniform classical H–H channels on reconstructed cables".into()
        } else {
            String::new()
        };
        cat["models"][k] = json!({
            "id": k,
            "runtime": k,
            "name": names[k],
            "revision": revision,
            "notes": notes,
            "archived": false,
        });
    }
    if !config["model_runtimes"].is_null() && !config["model_runtimes"].is_object() {
        bail!("model_runtimes must be an object");
    }
    for (k, v) in config["model_runtimes"].as_object().into_iter().flatten() {
        if !names[k].is_null() && k != "downloaded" {
            bail!("Cannot replace built-in runtime {k}");
        }
        let mut runtime = v
            .as_object()
            .cloned()
            .context("runtime must be an object")?;
        let mut entry = v["entrypoint"].as_str();
        if entry.is_none() {
            let launcher = v["launcher"]
                .as_str()
                .context("runtime requires an entrypoint")?;
            entry = Some(match v["interface"].as_str() {
                Some("python-v1") => launcher,
                None => {
                    runtime.insert("profile".into(), json!(launcher));
                    MORPH_ENTRY
                }
                Some(other) => bail!("Unknown runtime interface {other} for {k}"),
            });
        }
        let entry = entry.unwrap();
        if entry == MORPH_ENTRY {
            if !v["profile"]
                .as_str()
                .or_else(|| runtime.get("profile")?.as_str())
                .is_some_and(|p| Path::new(p).is_absolute())
            {
                bail!("Morphology runtime {k} requires an absolute profile path");
            }
        } else if !Path::new(entry).is_absolute()
            || !entry.ends_with(".py")
            || runtime.contains_key("profile")
        {
            bail!(
                "Runtime {k} requires an absolute Python entrypoint, or the Studio morphology entrypoint with a profile"
            );
        }
        runtime.remove("launcher");
        runtime.remove("interface");
        runtime.insert("entrypoint".into(), json!(entry));
        runtime.entry("name").or_insert_with(|| {
            if names[k].is_null() {
                json!(k)
            } else {
                names[k].clone()
            }
        });
        runtimes[k] = V::Object(runtime);
    }
    // The original local Mark profile predates the marks-model runtime ID.
    if is_mark_profile(&runtimes["downloaded"]) {
        cat["models"]["downloaded"]["name"] = json!("Mark’s Multicompartment Cortical Neuron Model");
    }
    if state.join("catalog.json").is_file() {
        let disk = read(state.join("catalog.json"))?;
        runtimes = overlay(runtimes, &disk["imports"]);
        for k in ["datasets", "models", "imports"] {
            cat[k] = overlay(cat[k].take(), &disk[k]);
        }
    }
    Ok((cat, runtimes))
}
fn is_mark_profile(runtime: &V) -> bool {
    Path::new(s(&runtime["profile"])).ends_with("mech-20261122/rerun.py")
}

fn sorted(dir: &Path) -> Vec<PathBuf> {
    let mut paths: Vec<_> = fs::read_dir(dir)
        .into_iter()
        .flatten()
        .filter_map(|e| Some(e.ok()?.path()))
        .collect();
    paths.sort();
    paths
}
fn allowed(k: &str) -> Vec<&'static str> {
    let mut keys: Vec<_> = SCHEMA["parameters"]
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .filter(|p| {
            if k == "lif" {
                !SCHEMA["builtins"]["lif"]["parameters"][p].is_null()
            } else {
                SCHEMA["builtins"]["lif"]["parameters"][p].is_null()
                    && !(k.starts_with("hh") && *p == "dendritic_ih_scale")
            }
        })
        .collect();
    keys.sort();
    keys
}
fn field(v: &V, name: &str, max: usize, required: bool) -> Result<String> {
    let Some(value) = v.as_str() else {
        return bad(format!("{name} must be text"));
    };
    let text = value.trim();
    if text.chars().count() > max || (required && text.is_empty()) {
        return bad(format!("Invalid {name} length"));
    }
    Ok(text.into())
}
fn storage_size(root: &Path) -> Result<V> {
    fn sum(root: &Path, skip: bool) -> Result<u64> {
        let mut total = 0;
        for e in fs::read_dir(root)? {
            let e = e?;
            if skip && e.file_name() == ".studio-index" {
                continue;
            }
            let p = e.path();
            if e.file_type()?.is_dir() {
                total += sum(&p, false)?
            } else if !p.is_dir() {
                total += p.metadata()?.len()
            }
        }
        Ok(total)
    }
    let idx = root.join(".studio-index");
    let reported = read(idx.join("size-report.json"))
        .ok()
        .and_then(|v| v["source_bytes"].as_u64());
    let bytes = match reported {
        Some(n) => n,
        None => sum(root, true)?,
    };
    Ok(json!({"data_bytes":bytes,"index_bytes":if idx.is_dir(){sum(&idx,false)?}else{0}}))
}
impl App {
    pub fn runtime(&self, key: &str) -> V {
        self.runtimes.lock().unwrap()[key].clone()
    }
    pub fn package_image(&self) -> Option<&str> {
        self.config["runtime_image"].as_str().filter(|image| {
            image.split_once("@sha256:").is_some_and(|(name, digest)| {
                !name.is_empty()
                    && !name.starts_with('-')
                    && !name.chars().any(char::is_whitespace)
                    && digest.len() == 64
                    && digest
                        .bytes()
                        .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
            })
        })
    }
    pub fn package_source(&self, request: &V) -> Result<V> {
        let mut input = tempfile::tempfile()?;
        serde_json::to_writer(&mut input, request)?;
        use std::io::Seek;
        input.rewind()?;
        let result = std::process::Command::new("python3")
            .arg("-I")
            .arg(self.root.join("studio/runtime_package.py"))
            .arg(self.state.join("runtime-packages"))
            .stdin(input)
            .output()?;
        if !result.status.success() {
            return bad(format!(
                "Runtime import: {}",
                String::from_utf8_lossy(&result.stderr)
                    .chars()
                    .take(1000)
                    .collect::<String>()
            ));
        }
        Ok(serde_json::from_slice(&result.stdout)?)
    }
    pub fn import_runtime(&self, request: &V) -> Result<V> {
        if self.package_image().is_none() {
            return bad("An operator must configure a digest-pinned runtime_image before imports");
        }
        let package = self.package_source(request)?;
        let key = format!("import-{}", id());
        let source = if request["kind"] == "git" {
            json!({"kind":"git","url":request["url"],"ref":request["ref"]})
        } else {
            json!({"kind":"zip"})
        };
        let runtime = json!({"name":package["name"],"entrypoint":package["entrypoint"],"source":source,"package":package});
        let model = json!({"id":key,"runtime":key,"name":package["name"],"revision":if source["kind"]=="git"{"Git · pinned per run"}else{"ZIP snapshot"},"archived":false,"notes":"","overrides":{}});
        let mut lock = self.catalog.lock().unwrap();
        let mut next = lock.clone();
        next["imports"][&key] = runtime.clone();
        next["models"][&key] = model.clone();
        write(&self.state.join("catalog.json"), &next)?;
        self.runtimes.lock().unwrap()[&key] = runtime;
        *lock = next;
        Ok(model)
    }
    pub fn engine(&self) -> PathBuf {
        PathBuf::from(s(&self.config["engine"]))
    }
    pub fn timestep_options(&self, key: &str) -> &'static [f64] {
        match s(&self.runtime(key)["entrypoint"]) {
            MORPH_ENTRY | POINT_ENTRY => &[0.025, 0.0125, 0.00625],
            _ => &[],
        }
    }
    pub fn supports_mpi(&self, key: &str) -> bool {
        let runtime = self.runtime(key);
        self.config["mpi_enabled"] != false
            && execution::supports_runtime(key)
            && runtime["entrypoint"] == MORPH_ENTRY
            && runtime["package"].is_null()
    }
    pub fn supports_field(&self, key: &str) -> bool {
        matches!(key, "published" | "downloaded" | "marks-model" | "hh-multicompartment")
            && self.runtime(key)["entrypoint"] == MORPH_ENTRY
    }
    pub fn model_supports(&self, key: &str, feature: &str) -> bool {
        let runtime = self.runtime(key);
        if runtime["entrypoint"] != MORPH_ENTRY && runtime["entrypoint"] != POINT_ENTRY {
            runtime["capabilities"][feature].as_bool().unwrap_or(false)
        } else {
            !point(key)
        }
    }
    pub fn files(&self, key: &str) -> Result<(PathBuf, Vec<PathBuf>, Vec<PathBuf>)> {
        let runtime = self.runtime(key);
        if !runtime["package"].is_null() {
            let package = &runtime["package"];
            let root = PathBuf::from(s(&package["root"]));
            let files = package["files"]
                .as_object()
                .context("Missing package source index")?
                .keys()
                .map(|p| root.join(p))
                .collect();
            return Ok((root, files, vec![]));
        }
        if runtime.is_null() {
            return missing("Unknown runtime");
        }
        if !SCHEMA["builtins"][key].is_null() {
            let root = self.root.join("studio");
            let mut files = vec![
                root.join("point_models.py"),
                root.join("model_parameters.py"),
            ];
            if key == "hh-multicompartment" {
                files.push(root.join("hh_morphology.py"))
            }
            return Ok((root, files, vec![]));
        }
        let (root, mut files) = if let Some(v) = runtime["profile"].as_str().or_else(|| {
            runtime["entrypoint"]
                .as_str()
                .filter(|p| Path::new(p).is_absolute())
        }) {
            let p = PathBuf::from(v);
            let r = p.parent().context("invalid launcher")?.to_path_buf();
            if runtime["entrypoint"] != MORPH_ENTRY {
                let mut files = vec![p];
                for source in strings(&runtime["sources"]) {
                    let path = Path::new(source);
                    if !path
                        .components()
                        .all(|c| matches!(c, std::path::Component::Normal(_)))
                    {
                        bail!("Model sources must be relative to the launcher's directory");
                    }
                    files.push(r.join(path));
                }
                (r, files)
            } else {
                (r.clone(), vec![p, r.join("cell_no_field.py")])
            }
        } else {
            let r = self.engine().join("vendor/aberra2018");
            (
                r.clone(),
                vec![
                    r.join("cells/L4_LBC_cACint209_1/biophysics.hoc"),
                    r.join("SOURCE_MANIFEST.json"),
                ],
            )
        };
        let mut libs = vec![];
        for p in sorted(&root.join("mechanisms")) {
            if p.extension().is_some_and(|e| e == "mod") {
                files.push(p)
            } else if p.join("libnrnmech.so").is_file() {
                libs.push(p.join("libnrnmech.so"))
            }
        }
        Ok((root, files, libs))
    }
    pub fn available(&self, key: &str) -> bool {
        (self.runtime(key)["package"].is_null() || self.package_image().is_some())
            && self.engine().join(".venv/bin/python").is_file()
            && self.files(key).is_ok_and(|(_, f, l)| {
                (!l.is_empty()
                    || !SCHEMA["builtins"][key].is_null()
                    || self.runtime(key)["entrypoint"] != MORPH_ENTRY)
                    && f.iter().all(|p| p.is_file())
            })
    }
    fn launch_files(&self) -> Vec<(&'static str, &'static str, &'static str)> {
        let mut steps = Vec::new();
        if self.config["scheduler"] == "slurm" {
            steps.push((
                "Submit job",
                "tools/slurm/jobs.py",
                "Submits the Studio job to the configured Slurm partition.",
            ));
            steps.push((
                "Slurm batch script",
                "tools/slurm/neuronsim.sbatch",
                "Launches the simulation inside its Slurm allocation and publishes completed recordings.",
            ));
        }
        steps.push((
            "Studio worker",
            "studio/engine.py",
            "Selects the model adapter for a single process or an MPI rank.",
        ));

        steps
    }
    pub fn launch_source(&self, key: &str, file: &str) -> Result<String> {
        if self.runtime(key).is_null()
            || !(self.launch_files().iter().any(|(_, p, _)| *p == file)
                || (self.runtime(key)["entrypoint"] == file && Path::new(file).is_relative()))
        {
            return missing("Unknown launch script");
        }
        let path = self.root.join(file);
        if !path.is_file() || !path.canonicalize()?.starts_with(self.root.canonicalize()?) {
            return missing("Launch script unavailable");
        }
        Ok(fs::read_to_string(path)?)
    }
    pub fn source(&self, key: &str, name: &str) -> Result<String> {
        let (root, files, _) = self.files(key)?;
        for p in files {
            if p.strip_prefix(&root).ok() == Some(Path::new(name))
                && p.is_file()
                && p.metadata()?.len() <= 262144
                && p.canonicalize()?.starts_with(root.canonicalize()?)
            {
                return Ok(String::from_utf8_lossy(&fs::read(p)?).into_owned());
            }
        }
        missing("Runtime source unavailable")
    }
    fn roots(&self) -> Vec<PathBuf> {
        if self.config["dataset_roots"].is_array() {
            strings(&self.config["dataset_roots"])
                .map(PathBuf::from)
                .collect()
        } else {
            self.config["data"]
                .as_object()
                .into_iter()
                .flatten()
                .filter_map(|(_, v)| Some(Path::new(s(v)).parent()?.to_path_buf()))
                .collect()
        }
    }
    pub fn list_catalog(&self, sizes: bool) -> Result<V> {
        let cat = self.catalog.lock().unwrap().clone();
        let mut datasets = vec![];
        for v in cat["datasets"].as_object().unwrap().values() {
            let mut e = v.clone();
            if sizes {
                let path = PathBuf::from(s(&v["path"]));
                e["size"] = self
                    .sizes
                    .lock()
                    .unwrap()
                    .entry(path.clone())
                    .or_insert_with(|| storage_size(&path).unwrap_or(V::Null))
                    .clone();
            }
            datasets.push(e)
        }
        let models = cat["models"]
            .as_object()
            .unwrap()
            .values()
            .map(|v| {
                let k = s(&v["runtime"]);
                overlay(
                    v.clone(),
                    &json!({"available":self.available(k),"point_model":point(k),"timesteps_ms":self.timestep_options(k),
                        "extracellular_field": self.supports_field(k),
                        "mpi": self.supports_mpi(k),
                        "branch_voltage": self.model_supports(k,"branch_voltage"),
                        "propagation_video": self.model_supports(k,"propagation_video"),
                        "target_compartments": self.model_supports(k,"target_compartments"),
                        "cable_settings": self.runtime(k)["entrypoint"] == MORPH_ENTRY,
                        "simulation_temperature": self.runtime(k)["entrypoint"] == MORPH_ENTRY || k == "hh"}),
                )
            })
            .collect::<Vec<_>>();
        let mut runtimes = vec![];
        let installed = self.runtimes.lock().unwrap().clone();
        for (k, r) in installed.as_object().unwrap() {
            let (root, files, libs) = self.files(k)?;
            let b = &SCHEMA["builtins"][k];
            let relative = |p: &PathBuf| {
                p.strip_prefix(&root)
                    .unwrap_or(p)
                    .to_string_lossy()
                    .into_owned()
            };
            let entry = s(&r["entrypoint"]);
            let mut steps: Vec<_> = self
                .launch_files()
                .into_iter()
                .map(|(label, file, description)| {
                    json!({
                        "label":label, "file":file, "description":description, "scope":"launch",
                        "available":self.root.join(file).is_file()
                    })
                })
                .collect();
            let entry_path = Path::new(entry);
            let (scope, source_name) = if entry_path.is_absolute() {
                ("model", entry_path.strip_prefix(&root)?.to_string_lossy())
            } else {
                ("launch", entry_path.to_string_lossy())
            };
            steps.push(
                json!({"label":"Model entry point","file":source_name,"scope":scope,
                "description":"Studio calls simulate(run) in this file.",
                "available":self.root.join(entry_path).is_file()}),
            );
            runtimes.push(json!({
                "id": k,
                "name": r["name"],
                "available": self.available(k),
                "folder": root,
                "python": self.engine().join(".venv/bin/python"),
                "entrypoint": entry,
                "built_in": !b.is_null(),
                "point_model": point(k),
                "parameters": allowed(k),
                "defaults": b.get("parameters").cloned().unwrap_or(json!({})),
                "mechanism_count": files.iter().filter(|p|p.extension().is_some_and(|x|x=="mod")).count(),
                "libraries": libs.iter().map(relative).collect::<Vec<_>>(),
                "launch_steps": steps,
                "import_source":r["source"], "import_revision":r["package"]["revision"],
                "profile_file": r["profile"].as_str().and_then(|p|Path::new(p).file_name()?.to_str()),
                "launcher_file": r["entrypoint"].as_str().filter(|p|Path::new(p).is_absolute()).and_then(|p|Path::new(p).strip_prefix(&root).ok()?.to_str()),
                "interface": "python-v1",
                "sources": files.iter().filter(|p|p.is_file()).map(relative).collect::<Vec<_>>(),
            }));
        }
        Ok(json!({
            "datasets": datasets,
            "models": models,
            "runtimes": runtimes,
            "parameters": SCHEMA["parameters"],
            "dataset_roots": self.roots(),
            "runtime_imports_enabled": self.package_image().is_some(),
        }))
    }
    pub fn refs(&self) -> Vec<(V, PathBuf)> {
        self.config["reference_runs"]
            .as_object()
            .into_iter()
            .flatten()
            .filter_map(|(k, v)| {
                let path = PathBuf::from(v.as_str().unwrap_or(s(&v["path"])));
                if !path.join("summary.json").is_file() {
                    return None;
                }
                let mut e = json!({"id":k});
                if v.is_object() {
                    for f in ["dataset", "model", "title"] {
                        if let Some(a) = v.get(f) {
                            e[f] = a.clone()
                        }
                    }
                } else {
                    let (d, m) = k.rsplit_once('-').unwrap_or(("", k));
                    e["dataset"] = json!(d);
                    e["model"] = json!(m)
                }
                Some((e, path))
            })
            .collect()
    }
    pub fn defaults(&self, kind: &str) -> V {
        let cat = self.catalog.lock().unwrap();
        // Mark's profile is registered as marks-model on AWS and downloaded locally.
        // Preserve catalog order among revisions and for the fallback.
        let local_mark = is_mark_profile(&self.runtime("downloaded"));
        let mut choices: Vec<_> = cat["models"]
            .as_object()
            .unwrap()
            .iter()
            .filter(|(_, v)| v["archived"] != true)
            .collect();
        choices.sort_by_key(|(_, v)| match s(&v["runtime"]) {
            "marks-model" => 0,
            "downloaded" if local_mark => 1,
            _ => 2,
        });
        let model = choices
            .into_iter()
            .find(|(_, v)| self.available(s(&v["runtime"])))
            .map(|(k, _)| k.as_str())
            .unwrap_or("");
        let minnie = kind == "minnie";
        json!({
            "model": model,
            "duration": 25,
            "simulation_temperature_c": 37.0,
            "onset": if minnie{5}else{0},
            "pulse": if minnie{10}else{1},
            "amplitude": if minnie{0.5}else{1.},
            "weight": 0.01,
            "threads": self.max_threads().min(16),
        })
    }
    pub fn max_threads(&self) -> u64 {
        self.config["max_threads"].as_u64().unwrap_or(16)
    }
    pub fn public_catalog(&self) -> Result<V> {
        let cat = self.list_catalog(false)?;
        let mut defaults = json!({});
        for k in SCHEMA["kinds"].as_object().unwrap().keys() {
            defaults[k] = self.defaults(k)
        }
        let datasets = cat["datasets"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| {
                let mut e = json!({"hidden":v["hidden"].as_bool().unwrap_or(false)});
                for k in ["id", "name", "revision", "kind", "archived"] {
                    e[k] = v[k].clone()
                }
                e
            })
            .collect::<Vec<_>>();
        let mut example = self.config["example"].clone();
        if example["experiment"].is_object() {
            let single_thread = cat["models"].as_array().unwrap().iter().any(|model| {
                model["id"] == example["experiment"]["model"] && model["runtime"] == "lif"
            });
            example["experiment"]["threads"] = json!(if single_thread {
                1
            } else {
                self.max_threads().min(16)
            });
        }
        Ok(overlay(
            self.compute_status(false)?,
            &json!({
                "datasets": datasets,
                "default_dataset": self.config["default_dataset"].as_str(),
                "models": cat["models"],
                "references": self.refs().into_iter().map(|(e,_)|e).collect::<Vec<_>>(),
                "max_threads": self.max_threads(),
                "sweep_limit": 16,
                "experiment_defaults": defaults,
                "example": example,
            }),
        ))
    }
    fn validate_source(&self, b: &V) -> Result<PathBuf> {
        let kind = s(&b["kind"]);
        if SCHEMA["kinds"][kind].is_null() {
            return bad("Choose a supported dataset format");
        }
        let path = PathBuf::from(field(&b["path"], "Dataset folder", 4096, true)?);
        let Ok(root) = path.canonicalize() else {
            return bad("Dataset folder unavailable");
        };
        if !path.is_absolute()
            || !self
                .roots()
                .iter()
                .any(|p| p.canonicalize().is_ok_and(|p| root.starts_with(p)))
        {
            return bad("Dataset folder must be inside a configured dataset root");
        }
        let files: &[&str] = match kind {
            "minnie" => &[
                "column/nodes.csv",
                "column/edges.csv",
                "column/summary.json",
                "reconstructions/manifest.json",
            ],
            "cortical-archive" => &["contacts.csv", "cells.csv"],
            _ => &["L23_all.csv"],
        };
        let inside = |p: &Path| p.canonicalize().is_ok_and(|v| v.starts_with(&root));
        for name in files {
            let p = root.join(name);
            if !p.is_file() || !inside(&p) {
                return bad(format!("Dataset folder needs a local {name}"));
            }
        }
        let swc = root.join(match kind {
            "minnie" => "reconstructions/swc",
            "cortical-archive" => "swc",
            _ => "SWC_L23",
        });
        if !swc.is_dir() || !inside(&swc) {
            return bad("Missing local SWC directory");
        }
        for f in fs::read_dir(&swc)? {
            let p = f?.path();
            if p.extension().is_some_and(|s| s == "swc") && !inside(&p) {
                return bad("SWC outside dataset");
            }
        }
        let result = (|| -> Result<()> {
            let d = dataset::Dataset::load(&json!({"kind":kind,"path":root}))?;
            if !d.cells.values().any(|v| v["eligible"] == true) {
                bail!("Dataset has no usable geometry")
            }
            if d.minnie {
                let manifest = read(root.join("reconstructions/manifest.json"))?;
                let records: HashSet<_> = manifest["records"]
                    .as_array()
                    .context("missing records")?
                    .iter()
                    .map(|v| s(&v["root_id"]))
                    .collect();
                if d.cells.keys().any(|k| {
                    !records.contains(k.as_str()) || !d.swc.join(format!("{k}.swc")).is_file()
                }) {
                    bail!("Missing reconstruction")
                }
            } else {
                let mut r = csv::Reader::from_path(&d.contacts)?;
                let headers = r.headers()?;
                for side in ["pre", "post"] {
                    for f in ["root_id", "position_x", "position_y", "position_z"] {
                        if !headers.iter().any(|h| h == format!("{side}_pt_{f}")) {
                            bail!("Missing contact coordinates or root IDs")
                        }
                    }
                }
            }
            d.verify()
        })();
        if let Err(e) = result {
            return bad(format!("Cannot read the prepared dataset ({e})"));
        }
        Ok(root)
    }
    pub fn change(&self, category: &str, key: Option<&str>, b: &V) -> Result<V> {
        if !matches!(category, "models" | "datasets") || !b.is_object() {
            return bad("Expected a catalog object");
        }
        let source = if category == "datasets" && key.is_none() {
            Some(self.validate_source(b)?)
        } else {
            None
        };
        let mut lock = self.catalog.lock().unwrap();
        let mut cat = lock.clone();
        let new = key.is_none();
        let generated = format!(
            "{}-{}",
            if category == "datasets" {
                "dataset"
            } else {
                "model"
            },
            &id()[..14]
        );
        let key = key.unwrap_or(&generated);
        let mut e = cat[category][key].clone();
        if !new && e.is_null() {
            return missing("Unknown catalog entry");
        }
        if new {
            e = json!({"id":key,"archived":false,"revision":field(&b["revision"],"Revision",100,true)?});
            if let Some(path) = source {
                if cat[category]
                    .as_object()
                    .unwrap()
                    .values()
                    .any(|v| v["path"] == json!(path) && v["kind"] == b["kind"])
                {
                    return bad("This dataset folder is already registered");
                }
                e["kind"] = b["kind"].clone();
                e["path"] = json!(path);
            } else {
                let k = s(&b["runtime"]);
                if !self.available(k) {
                    return bad("Choose an installed model runtime");
                }
                e["runtime"] = json!(k);
                let overrides = b.get("overrides").cloned().unwrap_or(json!({}));
                let Some(obj) = overrides.as_object() else {
                    return bad("Choose supported model parameters");
                };
                for (p, x) in obj {
                    if !allowed(k).contains(&p.as_str()) {
                        return bad("Choose supported model parameters");
                    }
                    let range = &SCHEMA["parameters"][p];
                    if !x.as_f64().is_some_and(|n| {
                        n >= range["min"].as_f64().unwrap() && n <= range["max"].as_f64().unwrap()
                    }) {
                        return bad(format!("Invalid {}", s(&range["name"])));
                    }
                }
                if k == "lif" {
                    let v = overlay(SCHEMA["builtins"][k]["parameters"].clone(), &overrides);
                    if ["rest_mv", "reset_mv"]
                        .iter()
                        .any(|p| v[p].as_f64() >= v["threshold_mv"].as_f64())
                    {
                        return bad("Resting and reset voltages must be below the spike threshold");
                    }
                }
                e["overrides"] = overrides;
                if !b["parent"].is_null() {
                    if cat["models"][s(&b["parent"])]["runtime"] != k {
                        return bad("Choose a parent model that uses the same runtime");
                    }
                    e["parent"] = b["parent"].clone()
                }
            }
        } else if category == "models"
            && ["runtime", "revision", "overrides", "parent"]
                .iter()
                .any(|p| b.get(p).is_some())
        {
            return bad("Save electrical changes as a new model revision");
        }
        e["name"] = json!(field(
            b.get("name").unwrap_or(&e["name"]),
            "Name",
            100,
            true
        )?);
        let empty = json!("");
        e["notes"] = json!(field(
            b.get("notes").or(e.get("notes")).unwrap_or(&empty),
            "Notes",
            2000,
            false
        )?);
        let Some(archived) = b.get("archived").unwrap_or(&e["archived"]).as_bool() else {
            return bad("Archive status must be true or false");
        };
        e["archived"] = json!(archived);
        if category == "datasets" {
            let hidden = b
                .get("hidden")
                .or(e.get("hidden"))
                .unwrap_or(&V::Bool(false))
                .as_bool();
            if hidden.is_none() || (hidden == Some(true) && !archived) {
                return bad("Only archived datasets can be hidden");
            }
            e["hidden"] = json!(hidden)
        }
        cat[category][key] = e.clone();
        write(&self.state.join("catalog.json"), &cat)?;
        *lock = cat;
        Ok(e)
    }
}
