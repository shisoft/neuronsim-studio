use anyhow::{ensure, Context, Result};
use std::{fs::File, io::Write};
use zip::{write::SimpleFileOptions, ZipWriter};

pub fn header(dtype: &str, shape: &[usize]) -> Result<Vec<u8>> {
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
pub fn entry(
    zip: &mut ZipWriter<&mut File>,
    name: &str,
    dtype: &str,
    shape: &[usize],
) -> Result<()> {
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
pub fn atomic_zip(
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
