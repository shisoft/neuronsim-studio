//! Render a Studio NEURON capture without loading the simulator.
#[path = "../video/legend.rs"]
mod legend;
#[path = "../video/scene.rs"]
mod scene;
use anyhow::{Context, Result, ensure};
use legend::{Legend, marker};
use neuronsim_studio::npz::Array;
use scene::{FRAME_HEIGHT, FRAME_WIDTH, Scene};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::{BufReader, BufWriter, Read, Write},
    path::Path,
    process::{Command, Stdio},
};
const FPS: u32 = 24;
#[derive(Deserialize)]
struct Soma {
    compartment: usize,
    position: [f32; 3],
}
#[derive(Deserialize)]
struct Capture {
    times: Vec<f64>,
    compartments: usize,
    #[serde(default)]
    shards: Vec<usize>,
    somas: HashMap<String, Soma>,
    targets: HashSet<String>,
    onset: f64,
    pulse: f64,
    field_v_m: Option<[f32; 3]>,
    field_onset: Option<f64>,
    field_pulse: Option<f64>,
}
struct Cell {
    index: usize,
    pos: [i32; 2],
    target: bool,
    spikes: Vec<f64>,
}
fn render(work: &Path, results: &Path, threads: usize) -> Result<()> {
    let capture: Capture =
        serde_json::from_reader(BufReader::new(File::open(work.join("capture.json"))?))?;
    ensure!(
        capture.compartments > 0
            && !capture.times.is_empty()
            && capture.times.len() <= 1201
            && capture.times.windows(2).all(|t| t[0] < t[1]),
        "Invalid frame schedule"
    );
    let row_size = capture
        .compartments
        .checked_mul(4)
        .context("Invalid frame size")?;
    let mut samples = Vec::new();
    let mut geometry = Vec::new();
    let mut total = 0usize;
    let sizes = if capture.shards.is_empty() {
        std::slice::from_ref(&capture.compartments)
    } else {
        &capture.shards
    };
    for (rank, &count) in sizes.iter().enumerate() {
        ensure!(
            count > 0 && count <= capture.compartments - total,
            "Invalid capture shard"
        );
        let folder = if capture.shards.is_empty() {
            work.to_owned()
        } else {
            work.join(format!("rank{rank:04}"))
        };
        let stream = File::open(folder.join("voltage.f32"))?;
        ensure!(
            Some(stream.metadata()?.len())
                == ((count * 4) as u64).checked_mul(capture.times.len() as u64),
            "Incomplete voltage recording"
        );
        samples.push((BufReader::new(stream), total * 4..(total + count) * 4));
        if !capture.shards.is_empty() {
            geometry.push((
                BufReader::new(File::open(folder.join("sections.bin"))?),
                count,
            ));
        }
        total += count;
    }
    ensure!(total == capture.compartments, "Missing voltage shards");
    let geometry_pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads)
        .build()?;
    let mut scene = geometry_pool.install(|| {
        let path = work.join("projected.bin");
        if !geometry.is_empty() {
            Scene::load_shards(geometry, capture.compartments)
        } else if path.is_file() {
            Scene::load_prepared(BufReader::new(File::open(path)?), capture.compartments)
        } else {
            Scene::load(
                BufReader::new(File::open(work.join("sections.bin"))?),
                capture.compartments,
            )
        }
    })?;
    drop(geometry_pool);
    let encoder_threads = (threads / 3).clamp(1, 4);
    let draw_pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads.saturating_sub(encoder_threads).max(1))
        .build()?;
    let legend = Legend::new(scene.scale)?;
    let field = capture
        .field_v_m
        .map(legend::FieldIndicator::new)
        .transpose()?;
    let path = results.join("recordings.npz");
    let times = Array::load(&path, "time_ms")?.vector()?;
    let roots = Array::load(&path, "root_ids")?.ids()?;
    let soma = Array::load(&path, "soma_mv")?;
    let spike_times = Array::load(&path, "spike_times_ms")?.vector()?;
    let spike_roots = Array::load(&path, "spike_root_ids")?.ids()?;
    ensure!(
        roots.len() == capture.somas.len()
            && soma.shape == [roots.len(), times.len()]
            && spike_times.len() == spike_roots.len(),
        "Mismatched soma recording dimensions"
    );
    let mut events: HashMap<String, Vec<f64>> = HashMap::new();
    for (root, t) in spike_roots.into_iter().zip(spike_times) {
        events.entry(root).or_default().push(t);
    }
    let mut cells = vec![];
    for id in roots {
        let cell = capture.somas.get(&id).context("Unknown recorded soma")?;
        ensure!(
            cell.compartment < capture.compartments,
            "Invalid soma compartment"
        );
        let mut spikes = events.remove(&id).unwrap_or_default();
        spikes.sort_by(f64::total_cmp);
        cells.push(Cell {
            index: cell.compartment,
            pos: scene.soma(cell.position),
            target: capture.targets.contains(&id),
            spikes,
        });
    }
    let mut summary: Value =
        serde_json::from_reader(BufReader::new(File::open(results.join("summary.json"))?))?;
    let video = tempfile::Builder::new()
        .prefix(".propagation-")
        .suffix(".mp4")
        .tempfile_in(results)?;
    let mut encoder = Command::new(encoder_path())
        .args([
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            &format!("{FRAME_WIDTH}x{FRAME_HEIGHT}"),
            "-framerate",
            &FPS.to_string(),
            "-filter_threads",
            "1",
            "-i",
            "pipe:0",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            &encoder_threads.to_string(),
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
        ])
        .arg(video.path())
        .stdin(Stdio::piped())
        .spawn()
        .context("Starting FFmpeg")?;
    let frames = (|| -> Result<()> {
        let mut stdin = encoder.stdin.take().context("Missing FFmpeg pipe")?;
        let mut pixels = legend.background.clone();
        let mut bytes = vec![0; row_size];
        let mut voltages = vec![0.; capture.compartments];
        for (frame, &t) in capture.times.iter().enumerate() {
            let sample = times.partition_point(|x| *x < t - 1e-8);
            ensure!(
                times.get(sample).is_some_and(|v| (v - t).abs() <= 1e-7),
                "Soma and video timestamps disagree at {t} ms"
            );
            for (stream, range) in &mut samples {
                stream.read_exact(&mut bytes[range.clone()])?;
            }
            for (v, b) in voltages.iter_mut().zip(bytes.as_chunks::<4>().0) {
                *v = f32::from_le_bytes(*b);
                ensure!(v.is_finite(), "Nonfinite voltage at frame {frame}");
            }
            draw_pool.install(|| scene.draw(&voltages, &mut pixels));
            let mut highlights = vec![];
            for (row, c) in cells.iter().enumerate() {
                let v = voltages[c.index];
                ensure!(
                    soma.at(row, sample)? as f32 == v,
                    "Soma voltage mismatch at frame {frame}, row {row}"
                );
                let recent = c
                    .spikes
                    .get(c.spikes.partition_point(|s| *s < t - 1.))
                    .is_some_and(|s| *s <= t + 1e-9);
                let color = scene::gray((v * 100.).round_ties_even() / 100.);
                if recent || c.target {
                    let active = t >= capture.onset && t < capture.onset + capture.pulse;
                    let radius = if c.target && (active || recent) { 5 } else { 3 };
                    highlights.push((c.pos, radius, c.target, color));
                } else {
                    marker(&mut pixels, c.pos, 2, false, color);
                }
            }
            for (p, r, diamond, color) in highlights {
                marker(&mut pixels, p, r, diamond, color);
            }
            legend.draw_scale(&mut pixels);
            if let Some(indicator) = &field {
                let start = capture.field_onset.unwrap_or(capture.onset);
                let end = start + capture.field_pulse.unwrap_or(capture.pulse);
                indicator.draw(&mut pixels, t >= start && t < end);
            }
            stdin.write_all(pixels.as_flattened())?;
            if frame % 100 == 0 || frame + 1 == capture.times.len() {
                println!(
                    "Propagation video: {}/{} frames",
                    frame + 1,
                    capture.times.len()
                );
            }
        }
        Ok(())
    })();
    if frames.is_err() {
        let _ = encoder.kill();
    }
    let status = encoder.wait()?;
    frames?;
    ensure!(
        status.success() && video.as_file().metadata()?.len() > 0,
        "FFmpeg encoding failed ({status})"
    );
    summary["propagation_video"] = json!({"frames":capture.times.len(),"fps":FPS,"frame_times_ms":capture.times,"branch_quantity":"absolute_membrane_potential_mv","branch_color_stops_mv":scene::STOPS.map(|s|s.0),"recorded_cells":cells.len(),"compartments":capture.compartments});
    let mut metadata = tempfile::NamedTempFile::new_in(results)?;
    serde_json::to_writer_pretty(metadata.as_file_mut(), &summary)?;
    metadata.flush()?;
    // Keep published recordings readable with the same shared-storage permissions.
    let permissions = std::fs::metadata(results.join("summary.json"))?.permissions();
    metadata.as_file().set_permissions(permissions.clone())?;
    video.as_file().set_permissions(permissions)?;
    video.persist(results.join("propagation.mp4"))?;
    metadata.persist(results.join("summary.json"))?;
    Ok(())
}
fn encoder_path() -> std::path::PathBuf {
    if let Some(path) = std::env::var_os("NEURONSIM_FFMPEG") {
        return path.into();
    }
    if let Some(path) = std::env::var_os("PATH").and_then(|v| {
        std::env::split_paths(&v)
            .map(|p| p.join("ffmpeg"))
            .find(|p| p.is_file())
    }) {
        return path;
    }
    // Older worker images ship a standalone FFmpeg in the shared engine environment.
    if let Some(prefix) = std::env::var_os("NEURONSIM_ENGINE_PREFIX") {
        let lib = Path::new(&prefix).join("lib");
        for version in std::fs::read_dir(lib).into_iter().flatten().flatten() {
            let binaries = version.path().join("site-packages/imageio_ffmpeg/binaries");
            for entry in std::fs::read_dir(binaries).into_iter().flatten().flatten() {
                if entry.file_name().to_string_lossy().starts_with("ffmpeg-")
                    && entry.path().is_file()
                {
                    return entry.path();
                }
            }
        }
    }
    "ffmpeg".into()
}
fn main() -> Result<()> {
    let args = std::env::args_os().skip(1).collect::<Vec<_>>();
    if args.len() == 4 && args[0] == "--prepare" {
        let count = args[1].to_string_lossy().parse::<usize>()?;
        let threads = args[3].to_string_lossy().parse::<usize>()?;
        ensure!(threads > 0, "CPU count must be positive");
        return rayon::ThreadPoolBuilder::new()
            .num_threads(threads)
            .build()?
            .install(|| {
                scene::prepare(
                    std::io::stdin().lock(),
                    BufWriter::new(File::create(&args[2])?),
                    count,
                )
            });
    }
    if args.len() == 1 && args[0] == "--check" {
        legend::load_font()?;
        let encoders = Command::new(encoder_path())
            .args(["-hide_banner", "-encoders"])
            .output()
            .context("Checking worker FFmpeg installation")?;
        ensure!(
            encoders.status.success()
                && String::from_utf8_lossy(&encoders.stdout)
                    .lines()
                    .any(|line| line.split_whitespace().nth(1) == Some("libx264")),
            "Worker FFmpeg requires libx264"
        );
        return Ok(());
    }
    ensure!(
        (2..=3).contains(&args.len()),
        "Usage: neuronsim-video CAPTURE_DIRECTORY RESULTS_DIRECTORY [CPUS]"
    );
    let threads = args
        .get(2)
        .map(|v| v.to_string_lossy().parse::<usize>())
        .transpose()?
        .unwrap_or(1);
    ensure!(threads > 0, "CPU count must be positive");
    render(Path::new(&args[0]), Path::new(&args[1]), threads)
}
