use super::*;
use chrono::Utc;
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, VecDeque},
    io::{Read, Seek, SeekFrom},
    os::unix::{fs::MetadataExt, process::CommandExt},
    process::{Command, Stdio},
    time::Instant,
};

const RETRY: &[&str] = &[
    "FAILED",
    "CANCELLED",
    "TIMEOUT",
    "OUT_OF_MEMORY",
    "NODE_FAIL",
    "BOOT_FAIL",
    "DEADLINE",
    "PREEMPTED",
    "INTERRUPTED",
];
const AXES: &[&str] = &[
    "duration",
    "amplitude",
    "onset",
    "pulse",
    "field_onset",
    "field_pulse",
    "weight",
    "compartments_per_cell",
];
fn terminal(s: &str) -> bool {
    s == "COMPLETED" || RETRY.contains(&s)
}
#[derive(Default)]
struct Queue {
    pending: VecDeque<String>,
    active: bool,
    process: Option<(String, i32)>,
}
#[derive(Default)]
pub struct Local {
    queue: Mutex<Queue>,
}
fn num(v: &V, low: f64, high: f64, label: &str) -> Result<f64> {
    if let Some(x) = v.as_f64()
        && x >= low
        && x <= high
    {
        return Ok(x);
    }
    bad(format!("{label} must be a number between {low} and {high}"))
}
fn whole(x: f64, label: &str) -> Result<u64> {
    if x.fract() != 0. {
        return bad(format!("{label} must be a whole number"));
    }
    Ok(x as u64)
}
fn signature(p: &Path) -> Result<V> {
    let m = p.metadata()?;
    Ok(json!([m.len(), m.mtime() * 1_000_000_000 + m.mtime_nsec()]))
}
fn hash(p: &Path) -> Result<String> {
    let mut d = Sha256::new();
    std::io::copy(
        &mut fs::File::open(p).with_context(|| format!("hashing {}", p.display()))?,
        &mut d,
    )?;
    Ok(format!("{:x}", d.finalize()))
}
fn node_status(state: &str, available: &str) -> &'static str {
    if available != "up" {
        return "unavailable";
    }
    let base = state.trim_end_matches(|c| "*~#!%$@^-?+".contains(c));
    let flags = &state[base.len()..];
    let online = matches!(
        base,
        "idle" | "mixed" | "allocated" | "completing" | "reserved" | "planned" | "degraded"
    );
    if matches!(
        base,
        "power_down" | "powered_down" | "powering_down" | "power_up" | "powering_up"
    ) || (online && flags.contains(['~', '#', '!', '%']))
    {
        "standby"
    } else if online && !flags.contains(['*', '$', '@', '^']) {
        "started"
    } else {
        "unavailable"
    }
}
impl App {
    fn slurm(&self) -> bool {
        self.config["scheduler"] == "slurm"
    }
    fn partition(&self) -> &str {
        self.config["partition"].as_str().unwrap_or("neuronsim")
    }
    fn scheduler(&self) -> &str {
        if self.slurm() { "slurm" } else { "local" }
    }
    pub fn compute_status(&self, resources: bool) -> Result<V> {
        if !self.slurm() {
            return Ok(
                json!({"scheduler":"local","scheduler_ready":true,"compute_status":"started"}),
            );
        }
        let mut status =
            json!({"scheduler":"slurm","scheduler_ready":false,"compute_status":"unavailable"});
        let mut cmd = Command::new("timeout");
        cmd.args(["2", "sinfo", "--noheader"])
            .env("LC_ALL", "C")
            .env("SLURM_BITSTR_LEN", "0");
        if resources {
            status["nodes"] = json!([]);
            status["partition"] = json!(self.partition());
            cmd.args(["--Node","--exact","--Format=NodeList:0|,PartitionName:0|,Available:0|,StateLong:0|,CPUsState:0|,Memory:0|,AllocMem:0|,Reason:0"]);
        } else {
            cmd.args([
                &format!("--partition={}", self.partition()),
                "--format=%a|%T",
            ]);
        };
        let Ok(out) = cmd.output() else {
            return Ok(status);
        };
        if !out.status.success() {
            return Ok(status);
        }
        status["scheduler_ready"] = json!(true);
        let mut nodes = BTreeMap::new();
        let mut states = HashSet::new();
        for line in String::from_utf8_lossy(&out.stdout).lines() {
            let f = line.splitn(8, '|').map(str::trim).collect::<Vec<_>>();
            if resources {
                let [name, member, up, state, cpus, mem, alloc, reason] = f.as_slice() else {
                    continue;
                };
                let cpus = cpus
                    .split('/')
                    .map(str::parse::<u64>)
                    .collect::<Result<Vec<_>, _>>();
                let (Ok(cpu), Ok(memory), Ok(used)) =
                    (cpus, mem.parse::<u64>(), alloc.parse::<u64>())
                else {
                    continue;
                };
                if cpu.len() != 4 {
                    continue;
                }
                let node=nodes.entry(name.to_string()).or_insert_with(||json!({
                    "name": name,
                    "state": state.to_lowercase(),
                    "partitions": {},
                    "cpus": cpu[3],
                    "cpus_allocated": cpu[0],
                    "memory_mib": memory,
                    "memory_allocated_mib": used,
                    "reason": if matches!(reason.to_lowercase().as_str(),"none"|"(null)"|"n/a"){""}else{reason},
                }));
                node["partitions"][member] = json!(up.to_lowercase());
                if *member == self.partition() {
                    states.insert(node_status(&state.to_lowercase(), &up.to_lowercase()));
                }
            } else if let [up, state] = f.as_slice() {
                states.insert(node_status(&state.to_lowercase(), &up.to_lowercase()));
            }
        }
        if resources {
            for node in nodes.values_mut() {
                node["status"] = json!(node_status(
                    s(&node["state"]),
                    if node["partitions"]
                        .as_object()
                        .unwrap()
                        .values()
                        .any(|v| v == "up")
                    {
                        "up"
                    } else {
                        "down"
                    }
                ))
            }
            status["nodes"] = json!(nodes.into_values().collect::<Vec<_>>())
        }
        status["compute_status"] = json!(if states.contains("started") {
            "started"
        } else if states.contains("standby") {
            "standby"
        } else {
            "unavailable"
        });
        Ok(status)
    }
    pub fn recover(&self) -> Result<()> {
        if !self.config["scheduler"].is_null()
            && !matches!(s(&self.config["scheduler"]), "slurm" | "local")
        {
            bail!("scheduler must be local or slurm")
        }
        for e in fs::read_dir(&self.state)? {
            let p = e?.path().join("state.json");
            if !p.is_file() {
                continue;
            }
            let v = read(&p)?;
            let state = s(&v["state"]);
            if (self.slurm() && state == "CREATED")
                || (!self.slurm() && matches!(state, "QUEUED" | "RUNNING"))
            {
                write(
                    &p,
                    &json!({"state":"INTERRUPTED","detail":"Studio restarted before the run finished"}),
                )?
            } else if state == "SUBMITTING" && !p.parent().unwrap().join("slurm/job.json").is_file()
            {
                write(
                    &p,
                    &json!({
                        "state": "SUBMISSION_UNKNOWN",
                        "detail": "Studio restarted before Slurm returned a submission receipt",
                    }),
                )?
            }
        }
        Ok(())
    }
    fn validate(&self, b: &V) -> Result<V> {
        if !b.is_object() {
            return bad("An experiment must be an object");
        }
        let key = s(&b["dataset"]);
        let cat = self.catalog.lock().unwrap().clone();
        let entry = &cat["datasets"][key];
        if entry.is_null() {
            return bad("Choose a dataset");
        }
        if entry["archived"] == true {
            return bad("Restore the dataset revision before starting a new experiment");
        }
        let d = self.dataset(key)?;
        let mut v = json!({"dataset":key,"model":b["model"]});
        for k in ["simulate", "stimulate", "branches"] {
            v[k] = b.get(k).cloned().unwrap_or(json!([]));
            let Some(ids) = v[k].as_array() else {
                return bad(format!("{k} must contain exact dataset cell IDs"));
            };
            let mut seen = HashSet::new();
            for x in ids {
                if !d.cells.contains_key(s(x)) {
                    return bad(format!("{k} must contain exact dataset cell IDs"));
                }
                if !seen.insert(s(x)) {
                    return bad(format!("{k} contains duplicate cell IDs"));
                }
            }
        }
        let roots: HashSet<_> = strings(&v["simulate"]).collect();
        if roots.is_empty() || roots.iter().any(|r| d.cells[*r]["eligible"] != true) {
            return bad("Select at least one usable simulation cell");
        }
        let targets = strings(&v["stimulate"]).count();
        let probes = strings(&v["branches"]).count();
        let field = &b["field_v_m"];
        let baseline = b["baseline"] == true;
        if baseline {
            if !d.minnie || targets != 0 || !field.is_null() || b["amplitude"].as_f64() != Some(0.) {
                return bad("Baseline simulations require no current targets, current or field");
            }
        }
        if (targets == 0 && field.is_null() && !baseline)
            || strings(&v["stimulate"])
                .chain(strings(&v["branches"]))
                .any(|r| !roots.contains(r))
        {
            return bad(
                "Stimulus targets and recording sites must belong to the simulated network",
            );
        }
        if baseline { v["baseline"] = json!(true); }
        if probes > 8 || (!d.minnie && (targets != 1 || probes > 0)) {
            return bad(
                "Archive datasets support one stimulus target and soma recording. Minnie supports cell skeleton recordings for up to eight cells.",
            );
        }
        let m = &cat["models"][s(&b["model"])];
        let runtime = s(&m["runtime"]);
        if m.is_null() || m["archived"] == true || !self.available(runtime) {
            return bad("Choose an active model with an installed runtime");
        }
        if !self.model_supports(runtime, "branch_voltage") && probes > 0 {
            return bad("This model does not support cell skeleton recording");
        }
        let video = b
            .get("propagation_video")
            .unwrap_or(&V::Bool(false))
            .as_bool()
            .ok_or_else(|| ApiError(400, "Propagation video must be on or off".into()))?;
        if video && (!d.minnie || !self.model_supports(runtime, "propagation_video")) {
            return bad("Propagation video requires a Minnie dataset and a multicompartment model");
        }
        let cable = self.runtime(runtime)["entrypoint"] == "studio/morphology_model.py";
        let grid = b.get("compartment_grid").and_then(V::as_str).unwrap_or("model_default");
        let defaults = self.defaults(s(&entry["kind"]));
        // An explicit null requests the model preset, including for legacy duplicates.
        let temperature = if (cable || runtime == "hh") && b.get("simulation_temperature_c").is_none() {
            &defaults["simulation_temperature_c"]
        } else {
            &b["simulation_temperature_c"]
        };
        if (!b["compartment_grid"].is_null() && !b["compartment_grid"].is_string())
            || !matches!(grid, "model_default" | "full_d_lambda")
        {
            return bad("Choose a valid compartment grid");
        }
        if !cable && grid != "model_default" {
            return bad("This model does not support a compartment grid");
        }
        if !cable && runtime != "hh" && !temperature.is_null() {
            return bad("This model does not support simulation temperature");
        }
        if grid == "full_d_lambda" {
            v["compartment_grid"] = json!(grid);
        }
        if !temperature.is_null() {
            v["simulation_temperature_c"] = json!(num(temperature, 0., 50., "Simulation temperature")?);
        }
        let target = &b["compartments_per_cell"];
        if !target.is_null() {
            if grid == "full_d_lambda" {
                return bad("A full d_lambda grid cannot be combined with a target compartment count");
            }
            if !self.model_supports(runtime, "target_compartments") {
                return bad("This model does not support a compartment target");
            }
            v["compartments_per_cell"] = json!(whole(
                num(target, 1., i32::MAX as f64, "Compartments per cell")?,
                "Compartments per cell"
            )?)
        } else {
            v["compartments_per_cell"] = V::Null
        }
        let duration = num(&b["duration"], 1., 1000., "Duration")?;
        if (duration * 10. - (duration * 10.).round()).abs() > 1e-9 {
            return bad("Duration must align with the 0.1 ms recording grid");
        }
        if !field.is_null() {
            if !d.minnie || !self.supports_field(runtime) {
                return bad("Extracellular fields require a supported multicompartment model and a Minnie dataset");
            }
            let components = field.as_array().filter(|a| a.len() == 3)
                .ok_or_else(|| ApiError(400, "Enter X, Y and Z field components in V/m".into()))?;
            for component in components {
                num(component, -1000., 1000., "Field component (V/m)")?;
            }
            if targets == 0 && b["amplitude"].as_f64() != Some(0.) {
                return bad("Choose clamp targets for current injection");
            }
            v["field_v_m"] = field.clone();
        }
        let mpi = d.minnie && self.supports_mpi(runtime);
        let max_threads = if runtime == "lif" || (!field.is_null() && !mpi) {
            1
        } else {
            self.max_threads()
        };
        let default_threads = json!(max_threads.min(16));
        let threads = whole(
            num(
                b.get("threads").unwrap_or(&default_threads),
                1.,
                max_threads as f64,
                "Threads",
            )?,
            "Threads",
        )?;
        let dt = num(
            b.get("dt_ms").unwrap_or(&json!(0.025)),
            0.00625,
            0.025,
            "Timestep",
        )?;
        if dt != 0.025 && (!d.minnie || !self.timestep_options(runtime).contains(&dt)) {
            return bad("Unsupported timestep for this dataset and model");
        }
        let onset = if d.minnie {
            num(
                b.get("onset").unwrap_or(&json!(0)),
                0.,
                duration,
                "Stimulus onset",
            )?
        } else {
            0.
        };
        let pulse = if d.minnie {
            num(
                b.get("pulse").unwrap_or(&json!(1)),
                dt,
                duration,
                "Pulse duration",
            )?
        } else {
            1.
        };
        if onset + pulse > duration + 1e-9 {
            return bad("The stimulus pulse extends past the simulation");
        }
        if !field.is_null() && targets > 0 {
            let start = num(&b["field_onset"], 0., duration, "Field onset")?;
            let width = num(&b["field_pulse"], dt, duration, "Field duration")?;
            if start + width > duration + 1e-9 {
                return bad("The field pulse extends past the simulation");
            }
            v["field_onset"] = json!(start);
            v["field_pulse"] = json!(width);
        } else if !b["field_onset"].is_null() || !b["field_pulse"].is_null() {
            return bad("Separate field timing requires both a field and clamp targets");
        }
        let name = b
            .get("name")
            .map(|v| {
                v.as_str()
                    .ok_or_else(|| ApiError(400, "Job name must be text".into()))
            })
            .transpose()?
            .unwrap_or("")
            .trim();
        if name.chars().count() > 80 || name.chars().any(char::is_control) {
            return bad("Job name must be printable and at most 80 characters");
        }
        v = overlay(
            v,
            &json!({
                "duration": duration,
                "dt_ms": dt,
                "onset": onset,
                "pulse": pulse,
                "threads": threads,
                "propagation_video": video,
                "amplitude": num(&b["amplitude"],-5.,5.,"Current")?,
                "weight": num(&b["weight"],0.,1.,"Synaptic conductance")?,
            }),
        );
        if mpi {
            // Store the selection scope so the worker resolves the same plan as the API.
            v["full_population"] = json!(v["simulate"].as_array().unwrap().len() == d.cells.len());
            let mut request = b.get("execution").cloned().unwrap_or_else(|| json!({}));
            if request.is_object()
                && request["mode"] != "manual"
                && request.get("total_cpus").is_none()
            {
                request["total_cpus"] = json!(threads);
            }
            if request["total_cpus"]
                .as_u64()
                .is_some_and(|n| n > max_threads)
            {
                return bad("CPU budget exceeds the configured limit");
            }
            let plan = execution::resolve(&json!({
                "experiment":v,"model_runtime":runtime,"dataset_kind":"minnie",
                "model_entrypoint":"studio/morphology_model.py","execution":request
            }))
            .map_err(|e| ApiError(400, e.to_string()))?;
            if plan.total_cpus as u64 > max_threads {
                return bad("Requested ranks and threads exceed the configured CPU limit");
            }
            v["threads"] = json!(plan.total_cpus);
            v["execution"] = request;
            v["layout"] = json!(plan);
        } else if !b["execution"].is_null() {
            return bad("MPI execution is unavailable for this model or dataset");
        }
        let name = if name.is_empty() {
            let mut changes = vec![];
            for (k, label, unit) in [
                ("duration", "duration", " ms"),
                ("amplitude", "current", " nA"),
                ("onset", "onset", " ms"),
                ("pulse", "pulse", " ms"),
                ("weight", "synapse", " µS"),
                ("threads", if mpi { "CPUs" } else { "threads" }, ""),
            ] {
                if v[k].as_f64() != defaults[k].as_f64() {
                    changes.push(format!("{label} {}{unit}", v[k].as_f64().unwrap()))
                }
            }
            if !field.is_null() {
                if targets > 0 {
                    changes.push(format!("clamp + field {field} V/m at {} ms for {} ms",
                        v["field_onset"], v["field_pulse"]));
                } else {
                    changes.push(format!("field {field} V/m"));
                }
            } else if baseline {
                changes.push("baseline".into());
            }
            if dt != 0.025 {
                changes.push(format!("dt {dt} ms"));
            }
            if v["model"] != defaults["model"] {
                changes.push(format!("model {} ({})", s(&m["name"]), s(&m["revision"])))
            }
            if grid == "full_d_lambda" {
                changes.push("full d_lambda grid".into());
            }
            if let Some(value) = v["simulation_temperature_c"].as_f64()
                && Some(value) != defaults["simulation_temperature_c"].as_f64()
            {
                changes.push(format!("{value} °C"));
            }
            if !target.is_null() {
                changes.push(format!("{} compartments/cell", v["compartments_per_cell"]))
            }
            for (k, label, expected) in [
                (
                    "simulate",
                    "cells",
                    d.cells.values().filter(|c| c["eligible"] == true).count(),
                ),
                ("stimulate", "targets", 1),
                (
                    "branches",
                    "cell skeleton recordings",
                    usize::from(d.minnie && self.model_supports(runtime, "branch_voltage")),
                ),
            ] {
                if k == "stimulate" && targets == 0 {
                    continue;
                }
                let n = strings(&v[k]).count();
                if n != expected {
                    changes.push(format!("{n} {label}"))
                }
            }
            if changes.is_empty() {
                changes.push("Default settings".into())
            }
            v["name_source"] = json!("auto");
            format!("{} · {}", s(&entry["name"]), changes.join(" · "))
        } else {
            v["name_source"] = json!("custom");
            name.into()
        };
        v["name"] = json!(name);
        Ok(v)
    }
    pub fn estimate_request(&self, b: &V) -> Result<V> {
        let v = self.validate(b)?;
        Ok(overlay(
            self.dataset(s(&v["dataset"]))?.topology(&v["simulate"])?,
            &json!({"job_name":v["name"],"layout":v["layout"]}),
        ))
    }
    pub fn compartments(&self, b: &V) -> Result<V> {
        if !b["dataset"].is_string() {
            return bad("Choose a dataset");
        }
        let key = s(&b["dataset"]);
        let d = self.dataset(key)?;
        let mut roots = strings(&b["cells"]).collect::<Vec<_>>();
        if roots.is_empty()
            || Some(roots.len()) != b["cells"].as_array().map(Vec::len)
            || roots.iter().copied().collect::<HashSet<_>>().len() != roots.len()
            || roots
                .iter()
                .any(|k| d.cells.get(*k).is_none_or(|v| v["eligible"] != true))
        {
            return bad("Choose usable cells from the dataset");
        }
        // Limit the interactive preview cost for dense proofread columns.
        // The solver still builds the full cell selection at native resolution.
        let sampled = roots.len() > 512;
        if sampled {
            roots.sort();
            roots = (0..64).map(|i| roots[i * (roots.len() - 1) / 63]).collect()
        }
        let _guard = self.operations.lock().unwrap();
        let cache = self
            .state
            .join("compartment-defaults")
            .join(format!("{key}.json"));
        let version = signature(&self.engine().join("neuronsim/cell.py"))?;
        let previous = if cache.is_file() {
            read(&cache)?
        } else {
            V::Null
        };
        let mut cells = if previous["version"] == version {
            previous["cells"].clone()
        } else {
            json!({})
        };
        let mut missing = vec![];
        let mut signatures = vec![];
        for &r in &roots {
            let p = d.swc.join(format!("{r}.swc"));
            let sig = signature(&p)?;
            if cells[r]["geometry"] != sig {
                missing.push(p);
                signatures.push((r, sig))
            }
        }
        if !missing.is_empty() {
            let dir = tempfile::tempdir()?;
            let output = dir.path().join("counts.json");
            let mut child = Command::new("timeout")
                .arg("300")
                .arg(self.engine().join(".venv/bin/python"))
                .arg(self.root.join("studio/compartment_defaults.py"))
                .arg(self.engine())
                .arg(&output)
                .env("NEURON_MODULE_OPTIONS", "-nogui")
                .env("OPENBLAS_NUM_THREADS", "1")
                .env("OMP_NUM_THREADS", "1")
                .stdin(Stdio::piped())
                .spawn()?;
            serde_json::to_writer(child.stdin.take().context("missing pipe")?, &missing)?;
            if !child.wait()?.success() {
                bail!("Could not measure native compartment counts")
            }
            let measured = read(output)?;
            for (k, sig) in signatures {
                cells[k] = json!({"geometry":sig,"count":measured[k]})
            }
            write(&cache, &json!({"version":version,"cells":cells}))?
        }
        let counts = roots
            .iter()
            .map(|r| {
                cells[r]["count"]
                    .as_u64()
                    .context("missing compartment count")
            })
            .collect::<Result<Vec<_>>>()?;
        let mut result = json!({
            "average": (counts.iter().sum::<u64>()as f64/counts.len()as f64).round_ties_even()as u64,
            "min": counts.iter().min(),
            "max": counts.iter().max(),
        });
        if sampled {
            result["sample_size"] = json!(counts.len())
        }
        Ok(result)
    }
    fn snapshot(&self, v: &V) -> Result<V> {
        let key = s(&v["dataset"]);
        let cat = self.catalog.lock().unwrap().clone();
        let e = &cat["datasets"][key];
        let d = self.dataset(key)?;
        let model = &cat["models"][s(&v["model"])];
        let runtime = s(&model["runtime"]);
        let engine = self.engine();
        let mut files = strings(&v["simulate"])
            .map(|k| d.swc.join(format!("{k}.swc")))
            .collect::<Vec<_>>();
        if d.minnie {
            for n in [
                "column/nodes.csv",
                "column/edges.csv",
                "column/summary.json",
                "reconstructions/manifest.json",
            ] {
                files.push(d.path.join(n))
            }
        } else {
            files.push(d.contacts.clone());
            if e["kind"] == "cortical-archive" {
                files.push(d.path.join("cells.csv"))
            }
        }
        let hashes = |files: Vec<PathBuf>, base: Option<&Path>| -> Result<V> {
            let mut result = json!({});
            for p in files {
                let k = if let Some(b) = base {
                    p.strip_prefix(b)?
                } else {
                    &p
                };
                result[k.to_str().context("invalid file name")?] = json!(hash(&p)?)
            }
            Ok(result)
        };
        let installed = self.runtime(runtime);
        let mut package = installed["package"].clone();
        if installed["source"]["kind"] == "git" {
            package = self.package_source(&installed["source"])?;
        }
        let mut entry = installed["entrypoint"].clone();
        let mut package_hashes = V::Null;
        if !package.is_null() {
            let image = self.package_image().context("Runtime imports disabled")?;
            package["image"] = json!(image);
            package["cache"] = json!(self.state.join("mechanism-cache"));
            entry = package["entrypoint"].clone();
            let root = Path::new(s(&package["root"]));
            package_hashes = json!({});
            for (file, hash) in package["files"]
                .as_object()
                .context("missing file hashes")?
            {
                package_hashes[root.join(file).to_str().context("invalid package path")?] =
                    hash.clone();
            }
        }
        let (_, mut models, libs) = self.files(runtime)?;
        models.extend(libs);
        if runtime == "hh-multicompartment" && !v["field_v_m"].is_null() {
            let mechanisms = engine.join("vendor/aberra2018/mechanisms");
            models.push(mechanisms.join("xtra.mod"));
            models.push(mechanisms.join("x86_64/libnrnmech.so"));
        }
        let mut code = [
            "engine.py",
            "provenance.py",
            "model_parameters.py",
            "worker_io.py",
            "model_api.py",
            "morphology_model.py",
            "cell_import.py",
        ]
        .map(|x| self.root.join("studio").join(x))
        .to_vec();
        if !package.is_null() {
            code.push(self.root.join("studio/package_worker.py"));
        }
        code.extend(
            [
                "Cargo.lock",
                "worker/Cargo.toml",
                "worker/src/lib.rs",
                "worker/src/archive.rs",
                "worker/src/prepare.rs",
                "worker/src/probe_geometry.rs",
            ]
            .map(|name| self.root.join(name)),
        );
        if v["layout"]["ranks"].as_u64().unwrap_or(1) > 1 {
            code.extend(
                [
                    "studio/parallel.py",
                    "worker/src/main.rs",
                    "worker/src/execution.rs",
                    "worker/src/partition.rs",
                    "worker/src/aggregate.rs",
                    "worker/src/recordings.rs",
                    "src/npz.rs",
                ]
                .map(|p| self.root.join(p)),
            );
        }
        if v["propagation_video"] == true {
            code.extend(
                [
                    "studio/propagation_video.py",
                    "src/bin/neuronsim-video.rs",
                    "src/video/scene.rs",
                    "src/video/legend.rs",
                    "src/npz.rs",
                ]
                .map(|x| self.root.join(x)),
            )
        }
        for e in fs::read_dir(engine.join("neuronsim"))? {
            let p = e?.path();
            if p.extension().is_some_and(|e| e == "py") {
                code.push(p)
            }
        }
        if !d.minnie && installed["entrypoint"] == "studio/morphology_model.py" {
            code.extend(
                [
                    "run_l23.py",
                    "analyze.py",
                    "published_swc.py",
                    "simulation_optimizations.py",
                ]
                .map(|x| engine.join("tools").join(x)),
            )
        }
        Ok(json!({
            "engine": engine,
            "dataset_revision": e["revision"],
            "data": d.path,
            "dataset_kind": e["kind"],
            "dataset_name": e["name"],
            "package":package,
            "model_entrypoint": entry,
            "model_profile": installed["profile"],
            "model_interface": "python-v1",
            "model_runtime": runtime,
            "model_name": model["name"],
            "model_revision": model["revision"],
            "model_overrides": model.get("overrides").cloned().unwrap_or(json!({})),
            "input_sha256": hashes(files,Some(&d.path))?,
            "model_sha256": if package_hashes.is_null(){hashes(models,None)?}else{package_hashes},
            "code_sha256": hashes(code,None)?,
            "topology": d.topology(&v["simulate"])?,
            "dt_ms": v["dt_ms"],
            "record_interval_ms": 0.1,
        }))
    }
    fn create(&self, v: &V, snapshot: &V, extra: &V) -> Result<V> {
        let key = id();
        let base = self.state.join(&key);
        let mut m = overlay(
            overlay(snapshot.clone(), extra),
            &json!({"id":key,"created":Utc::now().to_rfc3339(),"experiment":v}),
        );
        if !v["execution"].is_null() {
            m["execution"] = v["execution"].clone();
        }
        write(
            &base.join("state.json"),
            &json!({"state":if self.slurm(){"CREATED"}else{"QUEUED"}}),
        )?;
        write(&base.join("manifest.json"), &m)?;
        Ok(m)
    }
    fn adapter(&self, op: &str, base: &Path, args: &[String]) -> Result<V> {
        let result = Command::new("timeout")
            .arg("35")
            .arg(self.engine().join(".venv/bin/python"))
            .arg(self.root.join("tools/slurm/jobs.py"))
            .arg(op)
            .arg(base.join("slurm"))
            .args(args)
            .env(
                "NEURONSIM_SLURM_NAMESPACE",
                self.config["slurm_namespace"].as_str().unwrap_or("legacy"),
            )
            .output()?;
        if !result.status.success() {
            bail!("Slurm {op}: {}", String::from_utf8_lossy(&result.stderr))
        }
        Ok(serde_json::from_slice(&result.stdout)?)
    }
    fn submit(self: &Arc<Self>, m: &V) -> Result<()> {
        let key = s(&m["id"]);
        let base = self.state.join(key);
        let spec = &m["experiment"];
        if self.slurm() {
            let layout = &spec["layout"];
            let mpi = layout["ranks"].as_u64().unwrap_or(1) > 1;
            let mut args = vec![
                "--repo".into(),
                s(&m["engine"]).into(),
                "--runner".into(),
                if mpi { "studio-mpi" } else { "studio" }.into(),
                "--partition".into(),
                self.partition().into(),
                "--cpus".into(),
                if mpi {
                    &layout["threads_per_rank"]
                } else {
                    &spec["threads"]
                }
                .to_string(),
                "--job-name".into(),
                s(&spec["name"]).into(),
            ];
            if mpi {
                args.extend([
                    "--tasks".into(),
                    layout["ranks"].to_string(),
                    "--mpi-plugin".into(),
                    self.config["mpi_plugin"].as_str().unwrap_or("pmix").into(),
                ]);
            }
            if self.config["physical_cores_only"] == true {
                args.push("--one-thread-per-core".into())
            }
            args.extend([
                "--memory".into(),
                self.config["memory"].as_str().unwrap_or("12G").into(),
            ]);
            if let Some(t) = self.config["time"].as_str() {
                args.extend(["--time".into(), t.into()])
            }
            args.extend([
                "--".into(),
                if mpi {
                    self.worker_path()
                } else {
                    self.root.join("studio/engine.py")
                }
                .display()
                .to_string(),
                base.join("manifest.json").display().to_string(),
            ]);
            if mpi {
                args.push(self.root.display().to_string());
            }
            let p = base.join("state.json");
            write(&p, &json!({"state":"SUBMITTING"}))?;
            if let Err(e) = self.adapter("submit", &base, &args) {
                write(
                    &p,
                    &json!({"state":"SUBMISSION_UNKNOWN","detail":e.to_string()}),
                )?
            }
        } else {
            let mut q = self.local.queue.lock().unwrap();
            q.pending.push_back(key.into());
            if !q.active {
                q.active = true;
                let app = self.clone();
                std::thread::spawn(move || app.local_loop());
            }
        }
        Ok(())
    }
    fn local_loop(&self) {
        loop {
            let key = {
                let mut q = self.local.queue.lock().unwrap();
                match q.pending.pop_front() {
                    Some(k) => k,
                    None => {
                        q.active = false;
                        return;
                    }
                }
            };
            if let Err(e) = self.local_run(&key) {
                let mut q = self.local.queue.lock().unwrap();
                q.process = None;
                let path = self.state.join(key).join("state.json");
                if read(&path).ok().is_none_or(|v| v["state"] != "CANCELLED") {
                    let _ = write(&path, &json!({"state":"FAILED","detail":e.to_string()}));
                }
            }
        }
    }
    fn worker_path(&self) -> PathBuf {
        self.config["worker_path"]
            .as_str()
            .map(PathBuf::from)
            .unwrap_or_else(|| self.root.join("target/release/neuronsim-worker"))
    }
    fn local_run(&self, key: &str) -> Result<()> {
        let base = self.state.join(key);
        let path = base.join("state.json");
        let work = base.join(".work");
        let m = read(base.join("manifest.json"))?;
        let log = fs::File::create(base.join("local.log"))?;
        let started = Instant::now();
        let mut child = {
            let mut q = self.local.queue.lock().unwrap();
            if read(&path)?["state"] == "CANCELLED" {
                return Ok(());
            }
            let python = Path::new(s(&m["engine"])).join(".venv/bin/python");
            let mut command = if m["experiment"]["layout"]["ranks"].as_u64().unwrap_or(1) > 1 {
                let mut cmd = Command::new(self.worker_path());
                cmd.env("STUDIO_PYTHON", python)
                    .env("PYTHONUNBUFFERED", "1");
                cmd
            } else {
                let mut cmd = Command::new(python);
                cmd.arg("-u")
                    .arg(self.root.join("studio/engine.py"))
                    .arg("--threads")
                    .arg(m["experiment"]["threads"].to_string());
                cmd
            };
            let mut child = command
                .arg(base.join("manifest.json"))
                .arg("--output")
                .arg(&work)
                .stdout(log.try_clone()?)
                .stderr(log)
                .process_group(0)
                .spawn()?;
            if let Err(e) = write(&path, &json!({"state":"RUNNING"})) {
                let _ = child.kill();
                let _ = child.wait();
                return Err(e);
            }
            q.process = Some((key.into(), child.id() as i32));
            child
        };
        let status = child.wait()?;
        let mut q = self.local.queue.lock().unwrap();
        q.process = None;
        if read(&path)?["state"] == "CANCELLED" {
            return Ok(());
        }
        if !status.success()
            || ["summary.json", "recordings.npz"]
                .iter()
                .any(|n| !work.join("long_protocol").join(n).is_file())
        {
            bail!("Engine exited with {status}. See the job log.")
        }
        writeln!(
            fs::OpenOptions::new()
                .append(true)
                .open(base.join("local.log"))?,
            "Studio stage: publishing"
        )?;
        fs::rename(work, base.join("results"))?;
        write(
            &path,
            &json!({"state":"COMPLETED","elapsed_seconds":started.elapsed().as_secs_f64()}),
        )
    }
    pub fn launch(self: &Arc<Self>, b: &V) -> Result<V> {
        let v = self.validate(b)?;
        let m = self.create(&v, &self.snapshot(&v)?, &json!({}))?;
        self.submit(&m)?;
        self.info(s(&m["id"]))
    }
    fn base(&self, key: &str) -> Result<PathBuf> {
        let base = self.state.join(key);
        if key.len() != 32
            || !key
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            || !base.join("manifest.json").is_file()
        {
            return missing("Unknown run");
        }
        Ok(base)
    }
    fn runtime_file(&self, base: &Path) -> Result<PathBuf> {
        for folder in if self.slurm() {
            ["slurm/results", "slurm/.work/results"]
        } else {
            ["results", ".work"]
        } {
            let p = base.join(folder).join("runtime.json");
            if p.is_file() {
                return Ok(p);
            }
        }
        missing("Runtime details are unavailable for this run")
    }
    fn results(&self, base: &Path) -> PathBuf {
        base.join(if self.slurm() {
            "slurm/results/long_protocol"
        } else {
            "results/long_protocol"
        })
    }
    fn info(&self, key: &str) -> Result<V> {
        let base = self.base(key)?;
        let m = read(base.join("manifest.json"))?;
        self.manifest_info(key, base, m)
    }
    fn manifest_info(&self, key: &str, base: PathBuf, m: V) -> Result<V> {
        let path = base.join("state.json");
        let mut state = read(&path)?;
        const MISSING_RESULTS: &str = "Slurm finished without published recordings";
        // The worker publishes by atomic rename. NFS clients can briefly retain
        // a negative lookup after Slurm has confirmed completion.
        let awaiting_results = state["publication_started"].is_i64();
        let legacy_missing = state["state"] == "FAILED" && state["detail"] == MISSING_RESULTS;
        if self.slurm() && (awaiting_results || legacy_missing) {
            let folder = self.results(&base);
            if ["summary.json", "recordings.npz"]
                .iter()
                .all(|name| folder.join(name).is_file())
            {
                state = json!({"state":"COMPLETED","job_id":state["job_id"]});
                write(&path, &state)?;
            } else if awaiting_results
                && state["state"] != "FAILED"
                && chrono::Utc::now().timestamp() - state["publication_started"].as_i64().unwrap()
                    >= 120
            {
                state["state"] = json!("FAILED");
                state["detail"] = json!(MISSING_RESULTS);
                write(&path, &state)?;
            }
        } else if self.slurm()
            && !terminal(s(&state["state"]))
            && base.join("slurm/job.json").is_file()
        {
            match self.adapter("status", &base, &[]) {
                Ok(info) => {
                    let status = s(&info["slurm_state"])
                        .split_whitespace()
                        .next()
                        .unwrap_or("UNKNOWN")
                        .trim_end_matches('+');
                    state =
                        json!({"state":status,"job_id":info["job_id"],"detail":s(&info["reason"])});
                    if terminal(status) {
                        if status == "COMPLETED" && info["results_ready"] != true {
                            state["state"] = json!("COMPLETING");
                            state["publication_started"] = json!(chrono::Utc::now().timestamp());
                            state["detail"] = json!("Waiting for recordings on shared storage")
                        }
                        write(&path, &state)?
                    }
                }
                Err(e) => state = json!({"state":"UNKNOWN","detail":e.to_string()}),
            }
        }
        if state["state"] == "COMPLETED" {
            let previous = state.clone();
            if state["elapsed_seconds"].is_null() {
                let timing = if m["experiment"]["layout"]["ranks"].as_u64().unwrap_or(1) > 1 {
                    base.join("slurm/results/timing.json")
                } else {
                    base.join("slurm/results/execution.json")
                };
                if self.slurm() && timing.is_file() {
                    state = overlay(state, &read(timing)?)
                } else if let Ok(md) = base
                    .join(if self.slurm() {
                        "slurm/slurm.out"
                    } else {
                        "local.log"
                    })
                    .metadata()
                    && let (Ok(start), Ok(end)) = (md.created(), md.modified())
                    && let Ok(duration) = end.duration_since(start)
                {
                    state["elapsed_seconds"] = json!(duration.as_secs_f64());
                    state["elapsed_estimated"] = json!(true)
                }
            }
            if !m["experiment"]["compartments_per_cell"].is_null()
                && state["compartment_counts"].is_null()
                && let Ok(summary) = read(self.results(&base).join("summary.json"))
                && !summary["compartment_counts"].is_null()
            {
                state["compartment_counts"] = summary["compartment_counts"].clone()
            }
            if previous != state {
                write(&path, &state)?
            }
        }
        let mut info = overlay(m, &state);
        info["source"] = json!(self.scheduler());
        if terminal(s(&state["state"]))
            && let Ok(p) = self.runtime_file(&base)
        {
            info["runtime_versions"] = read(p)?
        }
        if !info["sweep"].is_null() {
            let sweep = &info["sweep"];
            let p = self
                .state
                .join("sweeps")
                .join(format!("{}.json", s(&sweep["id"])));
            let latest = if p.is_file() {
                let histories = read(p)?;
                let i = sweep["variant"]
                    .as_u64()
                    .context("missing variant")?
                    .checked_sub(1)
                    .context("invalid variant")? as usize;
                histories[i]
                    .as_array()
                    .and_then(|h| h.last())
                    .is_some_and(|v| v == key)
            } else {
                false
            };
            info["latest_attempt"] = json!(latest);
            info["retryable"] = json!(latest && RETRY.contains(&s(&state["state"])))
        }
        if !info["package"].is_null() {
            info["source_revision"] = info["package"]["revision"].clone();
        }
        for k in [
            "engine",
            "data",
            "package",
            "custom_launcher",
            "input_sha256",
            "model_sha256",
            "code_sha256",
        ] {
            info.as_object_mut().unwrap().remove(k);
        }
        Ok(info)
    }
    pub fn run_route(&self, key: &str, op: &str, q: &Query) -> Result<Reply> {
        match op {
            "status" => return ok(self.info(key)?),
            "manifest.json" => return Ok(Reply::File(self.base(key)?.join(op), true)),
            "runtime.json" => return Ok(Reply::File(self.runtime_file(&self.base(key)?)?, true)),
            "logs" => {
                let base = self.base(key)?;
                let files: &[&str] = if self.slurm() {
                    &["slurm/slurm.out", "slurm/slurm.err"]
                } else {
                    &["local.log"]
                };
                let mut text = String::new();
                for n in files {
                    let p = base.join(n);
                    if p.is_file() {
                        let mut f = fs::File::open(p)?;
                        f.seek(SeekFrom::Start(f.metadata()?.len().saturating_sub(12000)))?;
                        let mut b = vec![];
                        f.read_to_end(&mut b)?;
                        text.push_str(&String::from_utf8_lossy(&b));
                    }
                }
                return ok(json!({"log":text}));
            }
            _ => {}
        }
        let folder = if let Some((_, p)) = self.refs().into_iter().find(|(v, _)| v["id"] == key) {
            p
        } else {
            let base = self.base(key)?;
            if self.info(key)?["state"] != "COMPLETED" {
                return bad("This run has no completed results");
            }
            self.results(&base)
        };
        match op {
            "recordings.npz" | "branch_recordings.npz" | "summary.json" | "propagation.mp4" => {
                Ok(Reply::File(folder.join(op), op != "propagation.mp4"))
            }
            "overview" | "trace" | "frames" | "geometry" | "soma_voltage.csv" => {
                self.replay(folder, op, q)
            }
            _ => missing("Resource unavailable"),
        }
    }
    fn run_row(mut row: V, summary: bool) -> Result<V> {
        if summary {
            let exp = &mut row["experiment"];
            let count = exp["simulate"]
                .as_array()
                .context("missing simulated cells")?
                .len();
            exp.as_object_mut().unwrap().retain(|name, _| {
                matches!(
                    name.as_str(),
                    "dataset" | "model" | "name" | "duration" | "compartments_per_cell" | "layout"
                )
            });
            row["cell_count"] = json!(count);
            row.as_object_mut().unwrap().retain(|name, _| {
                matches!(
                    name.as_str(),
                    "id" | "job_id"
                        | "created"
                        | "state"
                        | "source"
                        | "detail"
                        | "model_name"
                        | "experiment"
                        | "cell_count"
                        | "elapsed_seconds"
                        | "elapsed_estimated"
                        | "compartment_counts"
                        | "sweep"
                        | "latest_attempt"
                        | "retryable"
                        | "runtime_versions"
                )
            });
        }
        Ok(row)
    }
    pub fn runs(&self, q: &Query) -> Result<V> {
        let summary = q.get("summary").is_some_and(|v| v == "1");
        let paged = q.contains_key("limit");
        let limit = match q.get("limit").map(|v| v.parse::<usize>()) {
            Some(Ok(n @ 1..=100)) => n,
            None => 50,
            _ => return bad("Run page size must be between 1 and 100"),
        };
        let mut recent = vec![];
        for e in fs::read_dir(&self.state)? {
            let p = e?.path();
            let m = p.join("manifest.json");
            if let Ok(meta) = m.metadata()
                && meta.is_file()
            {
                recent.push((
                    meta.modified()?,
                    p.file_name().unwrap().to_string_lossy().into_owned(),
                ))
            }
        }
        // Immutable manifest timestamps plus the id give stable page boundaries
        // even if a new job arrives between requests.
        recent.sort_unstable_by(|a, b| b.cmp(a));
        let mut seen = HashSet::new();
        let mut rows = Vec::with_capacity(limit);
        let mut extra = indexmap::IndexSet::new();
        let mut cursor = None;
        let mut more = false;
        let mut before = q.get("after").map(String::as_str);
        for (_, k) in recent {
            if let Some(after) = before {
                if k == after {
                    before = None;
                }
                seen.insert(k);
                continue;
            }
            if extra.contains(&k) && paged {
                continue;
            }
            let base = self.base(&k)?;
            let m = read(base.join("manifest.json"))?;
            if q.get("dataset").is_some_and(|d| m["experiment"]["dataset"] != *d) {
                continue;
            }
            let mut members = Vec::new();
            if let Some(key) = m["sweep"]["id"].as_str() {
                let p = self.state.join("sweeps").join(format!("{key}.json"));
                if p.is_file() {
                    for h in read(p)?.as_array().context("invalid sweep")? {
                        members.extend(strings(h).map(str::to_owned));
                    }
                }
                // A sweep belongs to the page containing its newest attempt.
                if paged && members.iter().any(|id| seen.contains(id)) {
                    continue;
                }
            }
            if rows.len() == limit {
                more = true;
                break;
            }
            extra.extend(members);
            rows.push(Self::run_row(self.manifest_info(&k, base, m)?, summary)?);
            seen.insert(k.clone());
            cursor = Some(k);
        }
        if before.is_some() {
            return bad("Unknown run cursor");
        }
        for k in extra {
            if !seen.contains(&k) {
                rows.push(Self::run_row(self.info(&k)?, summary)?);
            }
        }
        if paged {
            let mut page = json!({"next": cursor.filter(|_| more)});
            page["runs"] = V::Array(rows);
            Ok(page)
        } else {
            Ok(V::Array(rows))
        }
    }
    pub fn cancel(&self, key: &str) -> Result<V> {
        let base = self.base(key)?;
        let path = base.join("state.json");
        if self.slurm() {
            if terminal(s(&read(&path)?["state"])) {
                return bad("This run is no longer active");
            }
            self.adapter("cancel", &base, &[])?;
        } else {
            let q = self.local.queue.lock().unwrap();
            if !matches!(s(&read(&path)?["state"]), "RUNNING" | "QUEUED") {
                return bad("This run is no longer active");
            }
            write(&path, &json!({"state":"CANCELLED"}))?;
            if let Some((k, pid)) = &q.process
                && k == key
            {
                unsafe {
                    libc::kill(-*pid, libc::SIGTERM);
                }
            }
        }
        self.info(key)
    }
    pub fn sweep(self: &Arc<Self>, b: &V, preview: bool) -> Result<V> {
        let spec = &b["experiment"];
        if !spec.is_object() {
            return bad("A sweep requires an experiment");
        }
        let Some(axes) = b["axes"].as_object() else {
            return bad("Choose parameters to sweep");
        };
        if strings(&spec["stimulate"]).next().is_none() && axes.contains_key("amplitude") {
            return bad("Current sweeps require current injection");
        }
        if axes.contains_key("threads") {
            return bad("Compute threads are fixed across sweep variants");
        }
        if axes.is_empty() || axes.keys().any(|k| !AXES.contains(&k.as_str())) {
            return bad("Choose supported protocol or compute parameters to sweep");
        }
        let cat = self.catalog.lock().unwrap().clone();
        let dataset = &cat["datasets"][s(&spec["dataset"])];
        if dataset.is_null() {
            return bad("Choose a dataset");
        }
        let k = s(&cat["models"][s(&spec["model"])]["runtime"]);
        if dataset["kind"] != "minnie" && (axes.contains_key("onset") || axes.contains_key("pulse"))
        {
            return bad("Archive datasets use a fixed stimulus onset and pulse width");
        }
        if !self.model_supports(k, "target_compartments")
            && axes.contains_key("compartments_per_cell")
        {
            return bad("This model does not support a compartment target");
        }
        let mut variants = vec![json!({})];
        for &key in AXES {
            let Some(axis) = axes.get(key) else { continue };
            let Some(values) = axis.as_array() else {
                return bad("Expected sweep values");
            };
            if values.is_empty() || values.len() > 16 || variants.len() * values.len() > 16 {
                return bad("A sweep must contain 2 to 16 combinations");
            }
            for (i, val) in values.iter().enumerate() {
                if !(val.is_number() || (key == "compartments_per_cell" && val.is_null())) {
                    return bad("Invalid sweep value");
                }
                if values[..i].iter().any(|x| x.as_f64() == val.as_f64()) {
                    return bad("Sweep values must be unique");
                }
            }
            variants = variants
                .into_iter()
                .flat_map(|v| {
                    values.iter().map(move |x| {
                        let mut t = v.clone();
                        t[key] = x.clone();
                        t
                    })
                })
                .collect();
        }
        if variants.len() < 2 {
            return bad("A sweep must contain 2 to 16 combinations");
        }
        let mut specs = vec![];
        for (i, v) in variants.iter().enumerate() {
            match self.validate(&overlay(spec.clone(), v)) {
                Ok(v) => specs.push(v),
                Err(e) if e.downcast_ref::<ApiError>().is_some_and(|e| e.0 == 400) => {
                    return bad(format!("Combination {}: {e}", i + 1));
                }
                Err(e) => return Err(e),
            }
        }
        let name = s(&spec["name"]).trim();
        let name = if name.is_empty() {
            format!("{} parameter sweep", s(&dataset["name"]))
        } else {
            name.into()
        };
        if preview {
            return Ok(overlay(
                self.dataset(s(&spec["dataset"]))?
                    .topology(&specs[0]["simulate"])?,
                &json!({"job_name":name,"variants":variants,"layout":specs[0]["layout"]}),
            ));
        }
        let snap = self.snapshot(&specs[0])?;
        let key = id();
        let mut attempts = vec![];
        {
            let _guard = self.operations.lock().unwrap();
            for (i, v) in specs.iter().enumerate() {
                attempts.push(self.create(v,&snap,&json!({"sweep":{"id":key,"name":name,"variant":i+1,"attempt":1,"total":variants.len(),"values":variants[i]}}))?)
            }
            write(
                &self.state.join("sweeps").join(format!("{key}.json")),
                &json!(attempts.iter().map(|v| vec![&v["id"]]).collect::<Vec<_>>()),
            )?;
        }
        for m in &attempts {
            self.submit(m)?
        }
        Ok(json!({"id":key,"runs":attempts.iter().map(|v|&v["id"]).collect::<Vec<_>>()}))
    }
    pub fn retry(self: &Arc<Self>, key: &str) -> Result<V> {
        let attempt = {
            let _guard = self.operations.lock().unwrap();
            let mut m = read(self.base(key)?.join("manifest.json"))?;
            if self.info(key)?["retryable"] != true {
                return bad(
                    "Only the latest unsuccessful attempt of a sweep variant can be retried",
                );
            }
            let mut sweep = m["sweep"].clone();
            let spec = m["experiment"].clone();
            let p = self
                .state
                .join("sweeps")
                .join(format!("{}.json", s(&sweep["id"])));
            let mut histories = read(&p)?;
            let i = sweep["variant"]
                .as_u64()
                .context("invalid variant")?
                .checked_sub(1)
                .context("invalid variant")? as usize;
            let history = histories[i].as_array_mut().context("missing history")?;
            sweep["attempt"] = json!(history.len() + 1);
            for k in ["id", "created", "experiment", "sweep", "retry_of"] {
                m.as_object_mut().unwrap().remove(k);
            }
            let attempt = self.create(&spec, &m, &json!({"retry_of":key,"sweep":sweep}))?;
            history.push(attempt["id"].clone());
            write(&p, &histories)?;
            attempt
        };
        self.submit(&attempt)?;
        self.info(s(&attempt["id"]))
    }
}
