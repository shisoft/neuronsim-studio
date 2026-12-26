use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashSet;

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq, Debug)]
#[serde(rename_all = "lowercase")]
enum Mode {
    #[default]
    Auto,
    Manual,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Request {
    mode: Mode,
    nodes: Option<usize>,
    ranks: Option<usize>,
    threads_per_rank: Option<usize>,
    total_cpus: Option<usize>,
}

#[derive(Serialize, Debug)]
pub struct Execution {
    mode: Mode,
    nodes: usize,
    pub ranks: usize,
    pub threads_per_rank: usize,
    pub total_cpus: usize,
}

pub fn supports_runtime(runtime: &str) -> bool {
    matches!(
        runtime,
        "published" | "downloaded" | "marks-model" | "hh-multicompartment"
    )
}

pub fn resolve(job: &Value) -> Result<Execution> {
    let req: Request = job
        .get("execution")
        .map(|v| serde_json::from_value(v.clone()))
        .transpose()?
        .unwrap_or_default();
    ensure!(req.nodes.unwrap_or(1) == 1, "Only one node is supported");
    let spec = &job["experiment"];
    let ids = spec["simulate"]
        .as_array()
        .context("Missing cell selection")?;
    let selected: HashSet<_> = ids.iter().collect();
    ensure!(
        !ids.is_empty() && selected.len() == ids.len(),
        "Select unique cells"
    );
    for key in ["stimulate", "branches"] {
        if let Some(v) = spec.get(key) {
            let mut seen = HashSet::new();
            for id in v.as_array().context("Invalid cell list")? {
                ensure!(
                    selected.contains(id) && seen.insert(id),
                    "Invalid {key} selection"
                );
            }
        }
    }
    let runtime = job
        .get("model_runtime")
        .unwrap_or(&spec["model"])
        .as_str()
        .context("Missing model")?;
    let field = !spec["field_v_m"].is_null();
    let serial = runtime == "lif" || ids.len() == 1;
    let distributed = supports_runtime(runtime)
        && job.get("dataset_kind").unwrap_or(&spec["dataset"]) == "minnie"
        && job["package"].is_null()
        && (job["model_entrypoint"] == "studio/morphology_model.py"
            || (job["model_entrypoint"].is_null() && job["model_interface"] != "python-v1"));
    let (ranks, threads) = match req.mode {
        Mode::Manual => {
            let r = req.ranks.context("Missing ranks")?;
            let t = req.threads_per_rank.context("Missing threads_per_rank")?;
            ensure!(
                r > 0 && t > 0 && r <= ids.len() / t,
                "Each solver thread needs a cell"
            );
            ensure!(
                req.total_cpus.unwrap_or(r * t) == r * t,
                "CPU count must equal ranks times threads_per_rank"
            );
            ensure!(
                r == 1 || distributed,
                "Runtime, dataset or recording requires one rank"
            );
            ensure!(
                (!field || t == 1) && (!serial || r * t == 1),
                "Unsupported solver parallelism"
            );
            (r, t)
        }
        Mode::Auto => {
            ensure!(
                req.ranks.is_none() && req.threads_per_rank.is_none(),
                "Use manual mode to select ranks and threads"
            );
            // Legacy field manifests cap native threads, not the MPI process budget.
            let default = if field && distributed {
                16
            } else {
                spec["threads"].as_u64().unwrap_or(16) as usize
            };
            let cpus = req.total_cpus.unwrap_or(default).min(ids.len());
            ensure!(cpus > 0, "Expected a positive CPU budget");
            if serial {
                (1, 1)
            } else if !distributed {
                (1, if field { 1 } else { cpus })
            } else if field || spec["full_population"] == true {
                (cpus, 1)
            } else {
                let t = (1..=4).rev().find(|n| cpus % n == 0).unwrap();
                (cpus / t, t)
            }
        }
    };
    Ok(Execution {
        mode: req.mode,
        nodes: 1,
        ranks,
        threads_per_rank: threads,
        total_cpus: ranks * threads,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn job() -> Value {
        let cells: Vec<_> = (0..20).map(|i| i.to_string()).collect();
        json!({"experiment":{"model":"downloaded","dataset":"minnie","simulate":cells}})
    }

    #[test]
    fn automatic_layouts() {
        let mut j = job();
        let layout = |v: &Value| {
            let p = resolve(v).unwrap();
            (p.ranks, p.threads_per_rank)
        };
        for runtime in [
            "published",
            "marks-model",
            "downloaded",
            "hh-multicompartment",
        ] {
            j["model_runtime"] = json!(runtime);
            assert_eq!(layout(&j), (4, 4));
        }
        j["experiment"]["full_population"] = json!(true);
        assert_eq!(layout(&j), (16, 1));
        j["execution"] = json!({"mode":"manual","ranks":4,"threads_per_rank":4});
        assert_eq!(layout(&j), (4, 4));
        j["execution"] = json!({"mode":"auto","total_cpus":8});
        assert_eq!(layout(&j), (8, 1));
        j.as_object_mut().unwrap().remove("execution");
        j["experiment"]["full_population"] = json!(false);
        j["experiment"]["field_v_m"] = json!([1, 0, 0]);
        j["experiment"]["threads"] = json!(1);
        assert_eq!(layout(&j), (16, 1));
        j["experiment"]["propagation_video"] = json!(true);
        assert_eq!(layout(&j), (16, 1));
        let mut j = job();
        j["model_runtime"] = json!("lif");
        assert_eq!(layout(&j), (1, 1));
        j["model_runtime"] = json!("imported");
        assert_eq!(layout(&j), (1, 16));
        j["experiment"]["simulate"] = json!(["0"]);
        assert_eq!(layout(&j), (1, 1));
    }

    #[test]
    fn manual_limits() {
        let mut j = job();
        j["execution"] = json!({"mode":"manual","ranks":2,"threads_per_rank":3,"total_cpus":6});
        assert_eq!(resolve(&j).unwrap().total_cpus, 6);
        j["experiment"]["field_v_m"] = json!([1, 0, 0]);
        assert!(resolve(&j).is_err());
        for request in [
            json!({"nodes":2}),
            json!({"total_cpus":0}),
            json!({"mode":"manual","ranks":2,"threads_per_rank":1,"total_cpus":4}),
            json!({"mode":"manual","ranks":21,"threads_per_rank":1}),
        ] {
            j["execution"] = request;
            assert!(resolve(&j).is_err());
        }
    }
}
