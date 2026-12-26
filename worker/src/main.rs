//! Single-node local and Slurm launcher for resolved Studio manifests.
mod aggregate;
mod archive;
mod execution;
#[rustfmt::skip]
#[allow(dead_code)]
#[path = "../../src/npz.rs"]
mod npz;
mod partition;
mod prepare;
mod recordings;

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
        (args.len() == 3 || (args.len() == 5 && args[3] == "--slurm")) && args[1] == "--output",
        "Usage: neuronsim-worker MANIFEST --output NEW_DIRECTORY [--slurm MPI_PLUGIN]"
    );
    let input = fs::read_to_string(&args[0])?;
    let job: Value = serde_json::from_str(&input)?;
    let plan = execution::resolve(&job)?;
    let slurm = args.get(4);
    if slurm.is_some() {
        let allocated = |key: &str| -> Result<usize> {
            Ok(env::var(key)
                .with_context(|| format!("Missing {key}"))?
                .parse()?)
        };
        ensure!(
            plan.ranks > 1
                && allocated("SLURM_NTASKS")? == plan.ranks
                && allocated("SLURM_CPUS_PER_TASK")? == plan.threads_per_rank
                && allocated("SLURM_JOB_NUM_NODES")? == 1,
            "Slurm allocation differs from the requested MPI layout"
        );
    }
    if let Some(layout) = job["experiment"].get("layout") {
        ensure!(
            *layout == serde_json::to_value(&plan)?,
            "Execution plan has changed since submission"
        );
    }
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
        println!("Studio stage: preparing");
        let data = Path::new(job["data"].as_str().context("Missing data directory")?);
        rayon::ThreadPoolBuilder::new()
            .num_threads(plan.total_cpus)
            .build()?
            .install(|| {
                prepare::prepare(
                    &input,
                    &output,
                    Path::new(&args[0])
                        .parent()
                        .and_then(Path::parent)
                        .map(Path::to_owned),
                )
            })?;
        partition::split(
            &output,
            data,
            plan.ranks,
            plan.threads_per_rank,
            job["experiment"]["compartments_per_cell"].as_u64(),
        )?;
        let mut cmd = if let Some(plugin) = slurm {
            let mut cmd = Command::new("srun");
            let bind = if env::var("SLURM_THREADS_PER_CORE").as_deref() == Ok("1") {
                "threads"
            } else {
                "cores"
            };
            cmd.arg(format!("--mpi={}", plugin.to_string_lossy()))
                .arg("--kill-on-bad-exit=1")
                .arg("--nodes=1")
                .arg(format!("--ntasks={}", plan.ranks))
                .arg(format!("--cpus-per-task={}", plan.threads_per_rank))
                .arg(format!("--cpu-bind={bind}"));
            cmd
        } else {
            let mut cmd = Command::new("mpiexec");
            cmd.arg("-n").arg(plan.ranks.to_string());
            cmd
        };
        cmd.arg(python).args(["-m", "studio.parallel"]).arg(&output);
        cmd
    };
    cmd.env("NEURON_MODULE_OPTIONS", "-nogui")
        .env("OPENBLAS_NUM_THREADS", "1")
        .env("OMP_NUM_THREADS", "1")
        .env_remove("NEURONSIM_MPI_CAPTURE");
    let renderer = env::var_os("NEURONSIM_VIDEO_RENDERER")
        .map(PathBuf::from)
        .unwrap_or(env::current_exe()?.with_file_name("neuronsim-video"));
    let video = job["experiment"]["propagation_video"] == true;
    if video {
        cmd.env("NEURONSIM_VIDEO_RENDERER", &renderer);
    }
    if plan.ranks == 1 {
        return Err(cmd.exec()).context("Starting local Studio worker");
    }
    let scratch = if video {
        ensure!(
            Command::new(&renderer).arg("--check").status()?.success(),
            "Video renderer unavailable"
        );
        let dir = tempfile::Builder::new()
            .prefix(".capture-")
            .tempdir_in(&output)?;
        cmd.env("NEURONSIM_MPI_CAPTURE", dir.path());
        Some(dir)
    } else {
        None
    };
    let status = cmd.status().context("Starting local MPI ranks")?;
    ensure!(status.success(), "MPI ranks exited with {status}");
    aggregate::publish(
        &output,
        &job,
        &plan,
        scratch.as_ref().map(|s| (s.path(), renderer.as_path())),
    )?;
    // Keep diagnostics and connectivity, drop redundant voltage copies only after publication.
    if env::var_os("NEURONSIM_KEEP_SHARDS").as_deref() != Some(std::ffi::OsStr::new("1")) {
        for rank in 0..plan.ranks {
            let folder = output.join(format!("ranks/rank{rank:04}"));
            for name in [
                "branch_geometry.json",
                "long_protocol/recordings.npz",
                "long_protocol/branch_recordings.npz",
            ] {
                if let Err(e) = fs::remove_file(folder.join(name)) {
                    if e.kind() != std::io::ErrorKind::NotFound {
                        eprintln!("Could not remove duplicate {name}: {e}");
                    }
                }
            }
        }
    }
    Ok(())
}
