mod prepare;
mod probe_geometry;
use anyhow::{ensure, Context, Result};
use probe_geometry::write_probe_geometry;
use pyo3::{buffer::PyBuffer, prelude::*};
use std::{
    fs::File,
    io::{BufWriter, Write},
    path::PathBuf,
};
use zip::{write::SimpleFileOptions, ZipWriter};

#[pyfunction]
#[pyo3(signature=(manifest,output,sweep_parent=None))]
fn prepare_inputs(
    py: Python<'_>,
    manifest: String,
    output: PathBuf,
    sweep_parent: Option<PathBuf>,
) -> Result<()> {
    py.allow_threads(move || prepare::prepare(&manifest, &output, sweep_parent))
}
#[pyfunction]
fn sample_rows(
    py: Python<'_>,
    rows: Vec<PyBuffer<f64>>,
    stride: usize,
    output: PyBuffer<f64>,
) -> Result<()> {
    let dest = output
        .as_mut_slice(py)
        .context("Expected contiguous writable float64 output")?;
    ensure!(stride > 0 && !rows.is_empty(), "Invalid recording shape");
    let columns = rows[0].item_count().div_ceil(stride);
    ensure!(
        rows.len().checked_mul(columns) == Some(dest.len()),
        "Invalid output shape"
    );
    for (i, row) in rows.iter().enumerate() {
        let values = row
            .as_slice(py)
            .context("Expected contiguous native voltage vector")?;
        ensure!(
            values.len().div_ceil(stride) == columns,
            "Recording lengths differ"
        );
        for (a, b) in dest[i * columns..(i + 1) * columns]
            .iter()
            .zip(values.iter().step_by(stride))
        {
            a.set(b.get())
        }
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
fn save_branches(
    py: Python<'_>,
    path: PathBuf,
    times: PyBuffer<f64>,
    rows: Vec<PyBuffer<f64>>,
    stride: usize,
) -> Result<()> {
    ensure!(stride > 0, "Invalid stride");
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
        for row in rows {
            let row = row.as_slice(py).context("Invalid branch vector")?;
            ensure!(
                row.len().div_ceil(stride) == times.len(),
                "Invalid branch recording length"
            );
            for value in row.iter().step_by(stride) {
                let v = value.get() as f32;
                ensure!(v.is_finite(), "Nonfinite branch voltage");
                output.write_all(&v.to_le_bytes())?;
            }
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
                pointers
                    .call_method1("pset", (offset + registered, segment?.getattr("_ref_v")?))?;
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
            for j in 0..n3d {
                for attr in ["arc3d", "x3d", "y3d", "z3d"] {
                    let v: f64 = section.call_method1(attr, (j,))?.extract()?;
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
