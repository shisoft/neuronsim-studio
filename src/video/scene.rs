use anyhow::{Result, ensure};
use rayon::prelude::*;
use std::io::{BufRead, Read, Write};

pub const WIDTH: usize = 1440;
pub const HEIGHT: usize = 800;
pub const OFFSET: usize = 80;
pub const FRAME_WIDTH: usize = 1600;
pub const FRAME_HEIGHT: usize = 900;
pub type Rgb = [u8; 3];
pub const STOPS: [(f32, [f32; 4]); 7] = [
    (-80., [52., 78., 152., 0.18]),
    (-72., [49., 74., 99., 0.075]),
    (-69., [43., 60., 77., 0.05]),
    (-65., [45., 65., 84., 0.055]),
    (-55., [91., 176., 122., 0.55]),
    (0., [204., 206., 97., 1.15]),
    (52., [255., 225., 115., 1.5]),
];
pub fn shade(mv: f32) -> [f32; 4] {
    for pair in STOPS.windows(2) {
        let [(a, lo), (b, hi)] = [pair[0], pair[1]];
        if mv <= b {
            let t = ((mv - a) / (b - a)).clamp(0., 1.);
            return std::array::from_fn(|i| lo[i] + t * (hi[i] - lo[i]));
        }
    }
    STOPS.last().unwrap().1
}
pub fn gray(mv: f32) -> Rgb {
    [(90. + 155. * ((mv + 85.) / 115.).clamp(0., 1.)).round_ties_even() as u8; 3]
}
struct Edge {
    a: [f32; 2],
    b: [f32; 2],
    index: usize,
}
pub fn project([x, y, z]: [f32; 3]) -> [f32; 2] {
    let (sin, cos) = 0.27f32.sin_cos();
    [cos * x + sin * z, y]
}
fn bytes<const N: usize>(input: &mut impl Read) -> Result<[u8; N]> {
    let mut b = [0; N];
    input.read_exact(&mut b)?;
    Ok(b)
}
// Split each NEURON section at both morphology vertices and compartment boundaries.
fn project_sections(
    mut input: impl BufRead,
    count: usize,
    mut consume: impl FnMut(Vec<Edge>) -> Result<()>,
) -> Result<()> {
    let mut first = 0;
    while !input.fill_buf()?.is_empty() {
        // Bound temporary coordinates independently of the number of cells.
        let mut batch = Vec::new();
        let mut vertices = 0;
        while vertices < 65536 && !input.fill_buf()?.is_empty() {
            let segments = u32::from_le_bytes(bytes(&mut input)?) as usize;
            let n = u32::from_le_bytes(bytes(&mut input)?) as usize;
            ensure!(
                segments > 0 && segments <= count - first && n >= 2,
                "Invalid NEURON section"
            );
            let mut points = Vec::new();
            for _ in 0..n {
                let raw = bytes::<32>(&mut input)?;
                points.push(std::array::from_fn(|axis| {
                    f64::from_le_bytes(raw.as_chunks::<8>().0[axis])
                }));
            }
            batch.push((first, segments, points));
            vertices += n;
            first += segments;
        }
        let pieces: Result<Vec<_>> = batch
            .into_par_iter()
            .map(|(start, segments, points)| section_edges(start, segments, points))
            .collect();
        for piece in pieces? {
            consume(piece)?;
        }
    }
    ensure!(first == count && count > 0, "Incomplete geometry");
    Ok(())
}

fn edges(input: impl BufRead, count: usize) -> Result<Vec<Edge>> {
    let mut edges = Vec::new();
    project_sections(input, count, |piece| {
        edges.extend(piece);
        Ok(())
    })?;
    Ok(edges)
}

// Scratch format shared by the pre-solve geometry worker and the renderer.
pub fn prepare(input: impl BufRead, mut out: impl Write, count: usize) -> Result<()> {
    out.write_all(b"NSG1")?;
    out.write_all(&(count as u64).to_le_bytes())?;
    project_sections(input, count, |piece| {
        out.write_all(&(piece.len() as u64).to_le_bytes())?;
        for edge in piece {
            for coordinate in edge.a.into_iter().chain(edge.b) {
                out.write_all(&coordinate.to_le_bytes())?;
            }
            out.write_all(&(edge.index as u64).to_le_bytes())?;
        }
        Ok(())
    })?;
    out.write_all(&0u64.to_le_bytes())?;
    out.flush()?;
    Ok(())
}

fn section_edges(first: usize, segments: usize, points: Vec<[f64; 4]>) -> Result<Vec<Edge>> {
    ensure!(
        points.iter().flatten().all(|x| x.is_finite())
            && points.windows(2).all(|p| p[0][0] <= p[1][0]),
        "Invalid section coordinates"
    );
    let n = points.len();
    let mut edges = Vec::with_capacity(n + segments);
    let length = points[n - 1][0];
    ensure!(length > 0. && points[0][0] == 0., "Invalid section length");
    let mut cuts: Vec<_> = points.iter().map(|p| p[0]).collect();
    cuts.extend((1..segments).map(|i| length * (i as f64 / segments as f64)));
    cuts.sort_by(f64::total_cmp);
    cuts.dedup();
    let at = |arc: f64| {
        let next = points.partition_point(|p| p[0] <= arc);
        let a = points[next.saturating_sub(1)];
        let b = points[next.min(n - 1)];
        let t = if a[0] == b[0] {
            0.
        } else {
            (arc - a[0]) / (b[0] - a[0])
        };
        project(std::array::from_fn(|i| {
            (a[i + 1] + t * (b[i + 1] - a[i + 1])) as f32
        }))
    };
    for c in cuts.windows(2) {
        let seg = (((c[0] + c[1]) * 0.5 * segments as f64 / length) as usize).min(segments - 1);
        edges.push(Edge {
            a: at(c[0]),
            b: at(c[1]),
            index: first + seg,
        });
    }
    Ok(edges)
}
struct Line {
    x: f32,
    y: f32,
    dx: f32,
    dy: f32,
    steps: usize,
    weight: f32,
    index: usize,
}
impl Line {
    fn stroke(&self, mut plot: impl FnMut(usize, f32)) {
        for j in 0..self.steps {
            let t = (j as f32 + 0.5) / self.steps as f32;
            let x = self.x + t * self.dx;
            let y = self.y + t * self.dy;
            let (i, k) = (x as usize, y as usize);
            let pos = k * WIDTH + i;
            let (u, v) = (x - i as f32, y - k as f32);
            plot(pos, self.weight * (1. - u) * (1. - v));
            plot(pos + 1, self.weight * u * (1. - v));
            plot(pos + WIDTH, self.weight * (1. - u) * v);
            plot(pos + WIDTH + 1, self.weight * u * v);
        }
    }
}
const BAND_ROWS: usize = 32;
pub struct Scene {
    bands: Vec<Vec<usize>>,
    pub scale: f32,
    center: [f32; 2],
    lines: Vec<Line>,
    base: Vec<Rgb>,
    accum: Vec<[f32; 4]>,
    palette: Vec<[f32; 4]>,
    activity: Vec<[f32; 4]>,
}
impl Scene {
    pub fn load(input: impl BufRead, count: usize) -> Result<Self> {
        Self::from_edges(edges(input, count)?, count)
    }
    pub fn load_shards(
        inputs: impl IntoIterator<Item = (impl BufRead, usize)>,
        count: usize,
    ) -> Result<Self> {
        let mut all = Vec::new();
        let mut base = 0;
        for (input, size) in inputs {
            project_sections(input, size, |mut piece| {
                for edge in &mut piece {
                    edge.index += base;
                }
                all.extend(piece);
                Ok(())
            })?;
            base += size;
        }
        ensure!(base == count, "Geometry shard size mismatch");
        Self::from_edges(all, count)
    }
    pub fn load_prepared(mut input: impl BufRead, count: usize) -> Result<Self> {
        ensure!(
            &bytes::<4>(&mut input)? == b"NSG1"
                && u64::from_le_bytes(bytes(&mut input)?) == count as u64,
            "Mismatched prepared geometry"
        );
        let mut edges = Vec::new();
        loop {
            let n = u64::from_le_bytes(bytes(&mut input)?);
            if n == 0 {
                break;
            }
            for _ in 0..n {
                let mut coords = [0.; 4];
                for c in &mut coords {
                    *c = f32::from_le_bytes(bytes(&mut input)?);
                }
                let index = usize::try_from(u64::from_le_bytes(bytes(&mut input)?))?;
                ensure!(
                    index < count && coords.iter().all(|c| c.is_finite()),
                    "Invalid prepared edge"
                );
                edges.push(Edge {
                    a: [coords[0], coords[1]],
                    b: [coords[2], coords[3]],
                    index,
                });
            }
        }
        ensure!(input.fill_buf()?.is_empty(), "Trailing prepared geometry");
        ensure!(!edges.is_empty(), "Empty prepared geometry");
        Self::from_edges(edges, count)
    }
    fn from_edges(edges: Vec<Edge>, count: usize) -> Result<Self> {
        let mut lo = [f32::INFINITY; 2];
        let mut hi = [f32::NEG_INFINITY; 2];
        for edge in &edges {
            for p in [edge.a, edge.b] {
                for i in 0..2 {
                    lo[i] = lo[i].min(p[i]);
                    hi[i] = hi[i].max(p[i]);
                }
            }
        }
        let scale = ((WIDTH as f32 - 55.) / (hi[0] - lo[0]).max(1.))
            .min((HEIGHT as f32 - 20.) / (hi[1] - lo[1]).max(1.));
        let center = [(lo[0] + hi[0]) / 2., (lo[1] + hi[1]) / 2.];
        ensure!(
            scale.is_finite() && center.iter().all(|x| x.is_finite()),
            "Invalid projected geometry"
        );
        let mut density = vec![0.; WIDTH * HEIGHT];
        let mut lines = Vec::with_capacity(edges.len());
        for e in edges {
            let dx = (e.b[0] - e.a[0]) * scale;
            let dy = (e.b[1] - e.a[1]) * scale;
            let length = dx.hypot(dy);
            let steps = (length.ceil() as usize).max(1);
            let line = Line {
                x: (e.a[0] - center[0]) * scale + WIDTH as f32 / 2.,
                y: (e.a[1] - center[1]) * scale + HEIGHT as f32 / 2.,
                dx,
                dy,
                steps,
                weight: length / steps as f32,
                index: e.index,
            };
            line.stroke(|p, w| density[p] += w);
            lines.push(line);
        }
        // Each band owns its pixels and retains original stroke order, including
        // the extra row touched by bilinear coverage at band boundaries.
        let mut bands = vec![Vec::new(); HEIGHT.div_ceil(BAND_ROWS)];
        for (index, line) in lines.iter().enumerate() {
            let end = line.y + line.dy;
            let first = (line.y.min(end) as usize) / BAND_ROWS;
            let last = ((line.y.max(end) as usize) + 1).min(HEIGHT - 1) / BAND_ROWS;
            for band in &mut bands[first..=last] {
                band.push(index);
            }
        }
        let base = density
            .into_iter()
            .map(|d| [(19. + 24. * d / (d + 5.)) as u8; 3])
            .collect();
        Ok(Self {
            scale,
            center,
            lines,
            bands,
            base,
            accum: vec![[0.; 4]; WIDTH * HEIGHT],
            palette: (0..=1320).map(|i| shade(-80. + i as f32 / 10.)).collect(),
            activity: vec![[0.; 4]; count],
        })
    }
    pub fn soma(&self, xyz: [f32; 3]) -> [i32; 2] {
        let p = project(xyz);
        [
            (OFFSET as f32 + WIDTH as f32 / 2. + (p[0] - self.center[0]) * self.scale).round()
                as i32,
            (HEIGHT as f32 / 2. + (p[1] - self.center[1]) * self.scale).round() as i32,
        ]
    }
    pub fn draw(&mut self, voltage: &[f32], pixels: &mut [Rgb]) {
        self.activity
            .par_iter_mut()
            .zip(voltage.par_iter())
            .for_each(|(activity, v)| {
                *activity = self.palette[((v + 80.) * 10.).round().clamp(0., 1320.) as usize];
            });
        self.accum
            .par_chunks_mut(WIDTH * BAND_ROWS)
            .zip(pixels[..HEIGHT * FRAME_WIDTH].par_chunks_mut(FRAME_WIDTH * BAND_ROWS))
            .enumerate()
            .for_each(|(band, (accum, rows))| {
                let offset = band * BAND_ROWS * WIDTH;
                accum.fill([0.; 4]);
                for &index in &self.bands[band] {
                    let line = &self.lines[index];
                    let shade = self.activity[line.index];
                    line.stroke(|p, coverage| {
                        if let Some(dst) = accum.get_mut(p.wrapping_sub(offset)) {
                            let w = shade[3] * coverage;
                            dst[3] += w;
                            for c in 0..3 {
                                dst[c] += w * shade[c];
                            }
                        }
                    });
                }
                for (y, row) in rows.chunks_mut(FRAME_WIDTH).enumerate() {
                    for (x, pixel) in row[OFFSET..OFFSET + WIDTH].iter_mut().enumerate() {
                        let i = y * WIDTH + x;
                        let a = accum[i];
                        let bg = self.base[offset + i];
                        *pixel = if a[3] == 0. {
                            bg
                        } else {
                            std::array::from_fn(|c| {
                                ((0.34 * bg[c] as f32 + a[c]) / (0.34 + a[3])) as u8
                            })
                        };
                    }
                }
            });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn section() -> Vec<u8> {
        let mut data = Vec::new();
        data.extend(2_u32.to_le_bytes());
        data.extend(3_u32.to_le_bytes());
        for vertex in [[0., 0., 0., 0.], [1., 0., 1., 0.], [4., 0., 4., 0.]] {
            for value in vertex {
                data.extend(f64::to_le_bytes(value));
            }
        }
        data
    }
    #[test]
    fn splits_cables_at_morphology_vertices_and_voltage_boundaries() {
        let input = section();
        let lines = edges(input.as_slice(), 2).unwrap();
        let spans: Vec<_> = lines
            .iter()
            .map(|line| (line.a[1], line.b[1], line.index))
            .collect();
        assert_eq!(spans, [(0., 1., 0), (1., 2., 0), (2., 4., 1)]);
        assert!(edges(input.as_slice(), 3).is_err());
    }
    #[test]
    fn prepared_geometry_preserves_pixels_and_requires_complete_output() {
        let input = section().repeat(3);
        let mut scratch = Vec::new();
        prepare(input.as_slice(), &mut scratch, 6).unwrap();
        assert!(Scene::load_prepared(&scratch[..scratch.len() - 8], 6).is_err());
        let mut raw = Scene::load(input.as_slice(), 6).unwrap();
        let mut prepared = Scene::load_prepared(scratch.as_slice(), 6).unwrap();
        let draw = |scene: &mut Scene, threads| {
            let mut pixels = vec![[0; 3]; FRAME_WIDTH * FRAME_HEIGHT];
            rayon::ThreadPoolBuilder::new()
                .num_threads(threads)
                .build()
                .unwrap()
                .install(|| scene.draw(&[-75., -60., -30., -10., 10., 40.], &mut pixels));
            pixels
        };
        let expected = draw(&mut raw, 1);
        assert_eq!(expected, draw(&mut prepared, 4));
        let first = section();
        let other = first.repeat(2);
        let shards = [(first.as_slice(), 2), (other.as_slice(), 4)];
        assert!(Scene::load_shards(shards, 7).is_err());
        let mut distributed = Scene::load_shards(shards, 6).unwrap();
        assert_eq!(expected, draw(&mut distributed, 2));
    }
    #[test]
    fn preserves_absolute_voltage_colors_and_clamps_outliers() {
        for (mv, color) in STOPS {
            assert_eq!(shade(mv), color);
        }
        assert_eq!(shade(-100.), STOPS[0].1);
        assert_eq!(shade(70.), STOPS.last().unwrap().1);
        assert_eq!(gray(-85.), [90; 3]);
        assert_eq!(gray(30.), [245; 3]);
    }
}
