//! Local, one-node launcher for resolved Studio manifests.
mod execution;
mod partition;
mod prepare;

use anyhow::{ensure, Context, Result};
use serde_json::Value;
use std::{
    env, fs,
    os::unix::process::CommandExt,
    path::{Path, PathBuf},
    process::Command,
};

fn main() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    ensure!(
        args.len() == 3 && args[1] == "--output",
        "Usage: neuronsim-worker MANIFEST --output NEW_DIRECTORY"
    );
    let input = fs::read_to_string(&args[0])?;
    let job: Value = serde_json::from_str(&input)?;
    let plan = execution::resolve(&job)?;
    let output = PathBuf::from(&args[2]);
    fs::create_dir(&output).context("Choose a new output directory")?;
    let output = output.canonicalize()?;
    let python = env::var_os("STUDIO_PYTHON").unwrap_or_else(|| "python3".into());
    let execution = serde_json::to_string_pretty(&plan)?;
    println!("Studio execution {execution}");
    fs::write(output.join("execution.json"), execution)?;
    let manifest = output.join("worker-job.json");
    fs::write(&manifest, &input)?;
    let mut cmd = if plan.ranks == 1 {
        let mut cmd = Command::new(python);
        cmd.args(["-m", "studio.engine"])
            .arg(manifest)
            .arg("--output")
            .arg(&output)
            .arg("--threads")
            .arg(plan.threads_per_rank.to_string());
        cmd
    } else {
        let data = Path::new(job["data"].as_str().context("Missing data directory")?);
        rayon::ThreadPoolBuilder::new()
            .num_threads(plan.total_cpus)
            .build()?
            .install(|| prepare::prepare(&input, &output, None))?;
        partition::split(
            &output,
            data,
            plan.ranks,
            plan.threads_per_rank,
            job["experiment"]["compartments_per_cell"].as_u64(),
        )?;
        let mut cmd = Command::new("mpiexec");
        cmd.arg("-n")
            .arg(plan.ranks.to_string())
            .arg(python)
            .args(["-m", "studio.parallel"])
            .arg(&output);
        cmd
    };
    // Replace the coordinator so signals and exit status go directly to the launcher.
    let error = cmd
        .env("NEURON_MODULE_OPTIONS", "-nogui")
        .env("OPENBLAS_NUM_THREADS", "1")
        .env("OMP_NUM_THREADS", "1")
        .exec();
    Err(error).context("Starting local Studio worker")
}
