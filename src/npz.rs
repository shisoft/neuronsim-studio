use anyhow::{Context, Result, bail};
use std::{path::Path, process::Command};
pub struct Array {
    pub shape: Vec<usize>,
    bytes: Vec<u8>,
    offset: usize,
    kind: u8,
    width: usize,
    big: bool,
    fortran: bool,
}
impl Array {
    pub fn load(path: &Path, name: &str) -> Result<Self> {
        // unzip handles ZIP64 and the compressed and stored variants of NumPy archives.
        let out = Command::new("unzip")
            .arg("-p")
            .arg(path)
            .arg(format!("{name}.npy"))
            .output()?;
        if !out.status.success() {
            bail!("Missing {name} in {}", path.display())
        }
        let b = out.stdout;
        if b.get(..6) != Some(b"\x93NUMPY") {
            bail!("Invalid NumPy header")
        }
        let version = b.get(6).context("Short NumPy header")?;
        let (start, len) = match version {
            1 => (
                10,
                u16::from_le_bytes(b.get(8..10).context("short header")?.try_into()?) as usize,
            ),
            2 | 3 => (
                12,
                u32::from_le_bytes(b.get(8..12).context("short header")?.try_into()?) as usize,
            ),
            _ => bail!("Unsupported NumPy format"),
        };
        let offset = start + len;
        let header = std::str::from_utf8(b.get(start..offset).context("short header")?)?;
        let field = |name: &str| -> Result<&str> {
            Ok(header
                .split_once(&format!("'{name}'"))
                .context("missing NumPy field")?
                .1
                .trim_start()
                .strip_prefix(':')
                .context("invalid header")?
                .trim_start())
        };
        let desc = field("descr")?
            .trim_start_matches('\'')
            .split('\'')
            .next()
            .context("missing dtype")?
            .as_bytes();
        let kind = *desc.get(1).context("missing dtype")?;
        let mut width = std::str::from_utf8(&desc[2..])?.parse::<usize>()?;
        if kind == b'U' {
            width = width.checked_mul(4).context("overflow")?
        }
        let shape = field("shape")?
            .strip_prefix('(')
            .context("invalid shape")?
            .split(')')
            .next()
            .unwrap_or("")
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::parse)
            .collect::<Result<Vec<usize>, _>>()?;
        let size = shape
            .iter()
            .try_fold(width, |a, &b| a.checked_mul(b))
            .context("array too large")?;
        if b.len() - offset != size {
            bail!("Wrong array length")
        }
        let big = desc[0] == b'>';
        let fortran = field("fortran_order")?.starts_with("True");
        Ok(Self {
            shape,
            bytes: b,
            offset,
            kind,
            width,
            big,
            fortran,
        })
    }
    fn raw(&self, i: usize) -> &[u8] {
        let off = self.offset + i * self.width;
        &self.bytes[off..off + self.width]
    }
    fn uint(&self, b: &[u8]) -> u64 {
        if self.big {
            b.iter().fold(0, |v, &b| (v << 8) | u64::from(b))
        } else {
            b.iter().rev().fold(0, |v, &b| (v << 8) | u64::from(b))
        }
    }
    fn number(&self, i: usize) -> Result<f64> {
        let n = self.uint(self.raw(i));
        Ok(match (self.kind, self.width) {
            (b'f', 8) => f64::from_bits(n),
            (b'f', 4) => f32::from_bits(n as u32) as f64,
            (b'u', 1 | 2 | 4 | 8) => n as f64,
            (b'i', w @ (1 | 2 | 4 | 8)) => (((n << (64 - w * 8)) as i64) >> (64 - w * 8)) as f64,
            _ => bail!("Unsupported numeric dtype"),
        })
    }
    pub fn ids(&self) -> Result<Vec<String>> {
        if self.shape.len() != 1 {
            bail!("Expected vector of IDs")
        }
        (0..self.shape[0])
            .map(|i| {
                let raw = self.raw(i);
                Ok(match self.kind {
                    b'U' => raw
                        .as_chunks::<4>()
                        .0
                        .iter()
                        .map(|c| self.uint(c) as u32)
                        .take_while(|c| *c != 0)
                        .map(|c| char::from_u32(c).context("Invalid Unicode ID"))
                        .collect::<Result<String>>()?,
                    b'S' => std::str::from_utf8(raw)?.trim_end_matches('\0').into(),
                    b'u' => self.uint(raw).to_string(),
                    b'i' => {
                        if !matches!(self.width, 1 | 2 | 4 | 8) {
                            bail!("Unsupported integer dtype")
                        }
                        let shift = 64 - self.width * 8;
                        (((self.uint(raw) << shift) as i64) >> shift).to_string()
                    }
                    _ => bail!("Unsupported ID dtype"),
                })
            })
            .collect()
    }
    pub fn vector(&self) -> Result<Vec<f64>> {
        if self.shape.len() != 1 {
            bail!("Expected vector")
        }
        (0..self.shape[0]).map(|i| self.number(i)).collect()
    }
    pub fn at(&self, row: usize, col: usize) -> Result<f64> {
        if self.shape.len() != 2 || row >= self.shape[0] || col >= self.shape[1] {
            bail!("Invalid recording shape")
        }
        self.number(if self.fortran {
            col * self.shape[0] + row
        } else {
            row * self.shape[1] + col
        })
    }
    pub fn rounded(&self, row: usize, col: usize, scale: f64) -> Result<f64> {
        let x = self.at(row, col)?;
        Ok(if self.kind == b'f' && self.width == 4 {
            (((x as f32) * (scale as f32)).round_ties_even() / (scale as f32)) as f64
        } else {
            round(x, scale)
        })
    }
}
pub fn round(x: f64, scale: f64) -> f64 {
    (x * scale).round_ties_even() / scale
}
