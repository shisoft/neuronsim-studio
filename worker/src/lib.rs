mod prepare;
mod probe_geometry;
use anyhow::{ensure, Context, Result};
use probe_geometry::write_probe_geometry;
use pyo3::{buffer::PyBuffer, prelude::*};
use rayon::prelude::*;
use std::{
    fs::File,
    io::{BufWriter, Write},
    path::PathBuf,
};
use zip::{write::SimpleFileOptions, ZipWriter};

fn pool(threads: usize) -> Result<rayon::ThreadPool> {
    ensure!(threads > 0, "Worker CPU count must be positive");
    Ok(rayon::ThreadPoolBuilder::new()
        .num_threads(threads)
        .build()?)
}

#[pyfunction]
#[pyo3(signature=(manifest,output,sweep_parent=None,threads=1))]
fn prepare_inputs(
    py: Python<'_>,
    manifest: String,
    output: PathBuf,
    sweep_parent: Option<PathBuf>,
    threads: usize,
) -> Result<()> {
    py.allow_threads(move || {
        pool(threads)?.install(|| prepare::prepare(&manifest, &output, sweep_parent))
    })
}
// Recording vectors are pinned by PyBuffer for the whole synchronous call.
// NEURON has stopped writing before export and the caller retains the GIL.
// Consumers may read these slices on worker threads but must not release the
// GIL, mutate the inputs or let a slice outlive its exporting buffer.
fn recorded_values<'a>(buffer: &'a PyBuffer<f64>, py: Python<'a>) -> Result<&'a [f64]> {
    let values = buffer
        .as_slice(py)
        .context("Expected contiguous native float64 recording")?;
    if values.is_empty() {
        return Ok(&[]);
    }
    // as_slice verifies alignment, element type, length and C contiguity.
    Ok(unsafe { std::slice::from_raw_parts(buffer.buf_ptr().cast::<f64>(), values.len()) })
}

#[pyfunction]
#[pyo3(signature=(rows,stride,output,threads=1))]
fn sample_rows(
    py: Python<'_>,
    rows: Vec<PyBuffer<f64>>,
    stride: usize,
    output: PyBuffer<f64>,
    threads: usize,
) -> Result<()> {
    let dest = output
        .as_mut_slice(py)
        .context("Expected contiguous writable float64 output")?;
    ensure!(
        stride > 0 && !rows.is_empty() && threads > 0,
        "Invalid recording shape"
    );
    let columns = rows[0].item_count().div_ceil(stride);
    ensure!(
        rows.len().checked_mul(columns) == Some(dest.len()),
        "Invalid output shape"
    );
    let sources = rows
        .iter()
        .map(|row| {
            let values = recorded_values(row, py)?;
            ensure!(
                values.len().div_ceil(stride) == columns,
                "Recording lengths differ"
            );
            let dst = dest.as_ptr_range();
            let src = values.as_ptr_range();
            ensure!(
                dest.is_empty()
                    || dst.end as usize <= src.start as usize
                    || src.end as usize <= dst.start as usize,
                "Sampling output overlaps an input row"
            );
            Ok(values)
        })
        .collect::<Result<Vec<_>>>()?;
    if dest.is_empty() {
        return Ok(());
    }
    // The output is writable, pinned, and disjoint from every source. With
    // the GIL held no Python code can access it until all workers have joined.
    let out = unsafe { std::slice::from_raw_parts_mut(output.buf_ptr().cast::<f64>(), dest.len()) };
    let sample = |(to, from): (&mut [f64], &&[f64])| {
        for (d, s) in to.iter_mut().zip(from.iter().step_by(stride)) {
            *d = *s;
        }
    };
    if threads == 1 || rows.len() == 1 {
        out.chunks_mut(columns).zip(&sources).for_each(sample);
    } else {
        pool(threads)?.install(|| out.par_chunks_mut(columns).zip(&sources).for_each(sample));
    }
    Ok(())
}
fn header(dtype: &str, shape: &[usize]) -> Result<Vec<u8>> {
    ensure!(
        dtype.len() >= 3
            && matches!(dtype.as_bytes()[0], b'<' | b'>' | b'|')
            && dtype.as_bytes()[2..].iter().all(u8::is_ascii_digit),
        "Invalid dtype"
    );
    let mut dims = shape
        .iter()
        .map(ToString::to_string)
        .collect::<Vec<_>>()
        .join(", ");
    if shape.len() == 1 {
        dims.push(',');
    }
    let text = format!("{{'descr': '{dtype}', 'fortran_order': False, 'shape': ({dims}), }}");
    let mut h = text.into_bytes();
    h.resize((h.len() + 11).next_multiple_of(64) - 11, b' ');
    h.push(b'\n');
    let len = u16::try_from(h.len())?;
    let mut result = b"\x93NUMPY\x01\x00".to_vec();
    result.extend(len.to_le_bytes());
    result.extend(h);
    Ok(result)
}
type ArrayEntry = (String, String, Vec<usize>, PyBuffer<u8>);
fn entry(zip: &mut ZipWriter<&mut File>, name: &str, dtype: &str, shape: &[usize]) -> Result<()> {
    ensure!(
        name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_'),
        "Invalid NPZ entry name"
    );
    zip.start_file(
        format!("{name}.npy"),
        SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated)
            .large_file(true),
    )?;
    zip.write_all(&header(dtype, shape)?)?;
    Ok(())
}
fn atomic_zip(
    path: &std::path::Path,
    write: impl FnOnce(&mut ZipWriter<&mut File>) -> Result<()>,
) -> Result<()> {
    let mut temp =
        tempfile::NamedTempFile::new_in(path.parent().context("Missing NPZ directory")?)?;
    {
        let mut zip = ZipWriter::new(temp.as_file_mut());
        write(&mut zip)?;
        zip.finish()?;
    }
    temp.persist(path)?;
    Ok(())
}
#[pyfunction]
fn save_npz(py: Python<'_>, path: PathBuf, arrays: Vec<ArrayEntry>) -> Result<()> {
    atomic_zip(&path, |zip| {
        for (name, dtype, shape, buffer) in &arrays {
            entry(zip, name, dtype, shape)?;
            let width = dtype[2..]
                .parse::<usize>()?
                .checked_mul(if dtype.as_bytes()[1] == b'U' { 4 } else { 1 })
                .context("Invalid dtype width")?;
            let bytes = buffer.as_slice(py).context("Expected contiguous array")?;
            ensure!(
                shape.iter().try_fold(width, |n, &dim| n.checked_mul(dim)) == Some(bytes.len()),
                "Invalid array byte count"
            );
            let mut block = [0u8; 65536];
            for part in bytes.chunks(block.len()) {
                for (dst, src) in block.iter_mut().zip(part) {
                    *dst = src.get()
                }
                zip.write_all(&block[..part.len()])?;
            }
        }
        Ok(())
    })
}
#[pyfunction]
#[pyo3(signature=(path,times,rows,stride,threads=1))]
fn save_branches(
    py: Python<'_>,
    path: PathBuf,
    times: PyBuffer<f64>,
    rows: Vec<PyBuffer<f64>>,
    stride: usize,
    threads: usize,
) -> Result<()> {
    ensure!(stride > 0 && threads > 0, "Invalid stride or CPU count");
    let times = times.as_slice(py).context("Invalid times")?;
    atomic_zip(&path, |zip| {
        entry(zip, "time_ms", "<f8", &[times.len()])?;
        let mut output = BufWriter::with_capacity(65536, &mut *zip);
        for t in times {
            output.write_all(&t.get().to_le_bytes())?;
        }
        output.flush()?;
        drop(output);
        entry(zip, "segment_mv", "<f4", &[rows.len(), times.len()])?;
        let mut output = BufWriter::with_capacity(65536, zip);
        let samples = times.len();
        let sources = rows
            .iter()
            .map(|row| {
                let values = recorded_values(row, py)?;
                ensure!(
                    values.len().div_ceil(stride) == samples,
                    "Invalid branch recording length"
                );
                Ok(values)
            })
            .collect::<Result<Vec<_>>>()?;
        let count = sources
            .len()
            .checked_mul(samples)
            .context("Invalid branch dimensions")?;
        // Reuse at most four MiB, including for very long individual traces.
        let mut block = vec![[0u8; 4]; count.min(1 << 20)];
        let workers = if threads > 1 {
            Some(pool(threads)?)
        } else {
            None
        };
        let mut offset = 0;
        while offset < count {
            let len = block.len().min(count - offset);
            let convert = |(chunk, dest): (usize, &mut [[u8; 4]])| -> Result<()> {
                let mut pos = offset + chunk * 4096;
                let mut written = 0;
                while written < dest.len() {
                    let col = pos % samples;
                    let n = (samples - col).min(dest.len() - written);
                    let source = &sources[pos / samples][col * stride..];
                    for (d, v) in dest[written..written + n]
                        .iter_mut()
                        .zip(source.iter().step_by(stride))
                    {
                        let v = *v as f32;
                        ensure!(v.is_finite(), "Nonfinite branch voltage");
                        *d = v.to_le_bytes();
                    }
                    written += n;
                    pos += n;
                }
                Ok(())
            };
            if let Some(pool) = &workers {
                pool.install(|| {
                    block[..len]
                        .par_chunks_mut(4096)
                        .enumerate()
                        .try_for_each(convert)
                })?;
            } else {
                block[..len]
                    .chunks_mut(4096)
                    .enumerate()
                    .try_for_each(convert)?;
            }
            output.write_all(block[..len].as_flattened())?;
            offset += len;
        }
        output.flush()?;
        Ok(())
    })
}
#[pyfunction]
fn save_voltage_csv(
    py: Python<'_>,
    path: PathBuf,
    ids: Vec<String>,
    times: PyBuffer<f64>,
    matrix: PyBuffer<f64>,
) -> Result<()> {
    let t = times.as_slice(py).context("Invalid times")?;
    let v = matrix.as_slice(py).context("Invalid voltage array")?;
    ensure!(
        ids.len().checked_mul(t.len()) == Some(v.len()),
        "Unexpected voltage matrix shape"
    );
    let mut writer = csv::Writer::from_path(path)?;
    writer.write_record(std::iter::once("time_ms").chain(ids.iter().map(String::as_str)))?;
    for (j, tj) in t.iter().enumerate() {
        writer.write_field(tj.get().to_string())?;
        for i in 0..ids.len() {
            writer.write_field(v[i * t.len() + j].get().to_string())?;
        }
        writer.write_record(None::<&[u8]>)?;
    }
    writer.flush()?;
    Ok(())
}
#[pyclass]
struct CaptureStream {
    file: Option<BufWriter<File>>,
    count: usize,
    frames: usize,
    written: usize,
}
#[pymethods]
impl CaptureStream {
    #[new]
    fn new(path: PathBuf, count: usize, frames: usize) -> Result<Self> {
        ensure!(count > 0 && frames > 0, "Invalid capture dimensions");
        Ok(Self {
            file: Some(BufWriter::with_capacity(262144, File::create(path)?)),
            count,
            frames,
            written: 0,
        })
    }
    fn append(&mut self, py: Python<'_>, buffer: PyBuffer<f64>) -> Result<()> {
        let values = buffer.as_slice(py).context("Invalid capture buffer")?;
        ensure!(
            self.written < self.frames && values.len() == self.count,
            "Invalid propagation sample"
        );
        let out = self.file.as_mut().context("Capture closed")?;
        for x in values {
            let v = x.get() as f32;
            ensure!(v.is_finite(), "Nonfinite propagation sample");
            out.write_all(&v.to_le_bytes())?;
        }
        self.written += 1;
        Ok(())
    }
    fn finish(&mut self) -> Result<()> {
        ensure!(
            self.written == self.frames,
            "Incomplete propagation recording"
        );
        if let Some(mut f) = self.file.take() {
            f.flush()?;
        }
        Ok(())
    }
}
#[pyfunction]
fn sorted_events(
    py: Python<'_>,
    times: PyBuffer<f64>,
    gids: PyBuffer<f64>,
    lookup: std::collections::HashMap<i64, String>,
) -> Result<(Vec<f64>, Vec<String>)> {
    let times = times.as_slice(py).context("Invalid spike times")?;
    let gids = gids.as_slice(py).context("Invalid spike IDs")?;
    ensure!(times.len() == gids.len(), "Mismatched spike arrays");
    let mut events = times
        .iter()
        .zip(gids)
        .map(|(t, g)| (t.get(), g.get() as i64))
        .collect::<Vec<_>>();
    events.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    events
        .into_iter()
        .map(|(t, g)| Ok((t, lookup.get(&g).context("Missing spike GID")?.clone())))
        .collect::<Result<Vec<_>>>()
        .map(|v| v.into_iter().unzip())
}
#[pyfunction]
fn load_wiring(py: Python<'_>, path: PathBuf) -> Result<(PyObject, Vec<bool>)> {
    #[derive(serde::Deserialize)]
    struct Wiring {
        pairs: Vec<(usize, usize, u64)>,
        inhibitory: Vec<bool>,
    }
    let wiring: Wiring = serde_json::from_reader(std::io::BufReader::new(File::open(path)?))?;
    let dict = pyo3::types::PyDict::new_bound(py);
    for (a, b, n) in wiring.pairs {
        dict.set_item((a, b), n)?;
    }
    Ok((dict.into_py(py), wiring.inhibitory))
}
/// Register PtrVector entries in the same order as the section geometry on disk.
#[pyfunction]
fn bind_sections(
    path: PathBuf,
    roots: Vec<String>,
    sections: &Bound<'_, PyAny>,
    pointers: &Bound<'_, PyAny>,
    count: usize,
) -> Result<std::collections::HashMap<String, usize>> {
    use pyo3::types::PyDict;
    let mut writer = BufWriter::new(File::create(path)?);
    let mut offset = 0usize;
    let mut somas = std::collections::HashMap::new();
    let set_pointer = pointers.getattr("pset")?;
    for (i, root) in roots.iter().enumerate() {
        let mapping = sections.get_item(root)?;
        let mapping = mapping
            .downcast::<PyDict>()
            .map_err(|_| anyhow::anyhow!("Expected section name mapping"))?;
        for (name, section) in mapping.iter() {
            let nseg = section.getattr("nseg")?.extract::<u32>()?;
            let n3d = section.call_method0("n3d")?.extract::<u32>()?;
            if offset + nseg as usize > count {
                anyhow::bail!("Invalid compartment count");
            }
            let mut registered = 0;
            for segment in section.iter()? {
                set_pointer.call1((offset + registered, segment?.getattr("_ref_v")?))?;
                registered += 1;
            }
            if registered != nseg as usize {
                anyhow::bail!("Invalid section segment count");
            }
            if name.extract::<String>()? == "soma_0" {
                somas.insert(root.clone(), offset + nseg as usize / 2);
            }
            writer.write_all(&nseg.to_le_bytes())?;
            writer.write_all(&n3d.to_le_bytes())?;
            let coordinates = [
                section.getattr("arc3d")?,
                section.getattr("x3d")?,
                section.getattr("y3d")?,
                section.getattr("z3d")?,
            ];
            for j in 0..n3d {
                for coordinate in &coordinates {
                    let v: f64 = coordinate.call1((j,))?.extract()?;
                    writer.write_all(&v.to_le_bytes())?;
                }
            }
            offset += registered;
        }
        if (i + 1) % 250 == 0 {
            println!(
                "Prepared video geometry for {}/{} skeletons",
                i + 1,
                roots.len()
            );
        }
    }
    writer.flush()?;
    if offset != count || somas.len() != roots.len() {
        anyhow::bail!("Incomplete propagation geometry");
    }
    Ok(somas)
}

#[pymodule]
fn neuronsim_worker(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prepare_inputs, m)?)?;
    m.add_function(wrap_pyfunction!(sample_rows, m)?)?;
    m.add_function(wrap_pyfunction!(save_npz, m)?)?;
    m.add_function(wrap_pyfunction!(save_branches, m)?)?;
    m.add_function(wrap_pyfunction!(save_voltage_csv, m)?)?;
    m.add_function(wrap_pyfunction!(load_wiring, m)?)?;
    m.add_function(wrap_pyfunction!(sorted_events, m)?)?;
    m.add_function(wrap_pyfunction!(bind_sections, m)?)?;
    m.add_function(wrap_pyfunction!(write_probe_geometry, m)?)?;
    m.add_class::<CaptureStream>()?;
    Ok(())
}
