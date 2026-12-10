use anyhow::{Result, ensure};
use std::io::{BufRead, Read};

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
fn project([x, y, z]: [f32; 3]) -> [f32; 2] {
    let (sin, cos) = 0.27f32.sin_cos();
    [cos * x + sin * z, y]
}
fn bytes<const N: usize>(input: &mut impl Read) -> Result<[u8; N]> {
    let mut b = [0; N];
    input.read_exact(&mut b)?;
    Ok(b)
}
// Split each NEURON section at both morphology vertices and compartment boundaries.
fn edges(mut input: impl BufRead, count: usize) -> Result<Vec<Edge>> {
    let mut edges = vec![];
    let mut first = 0;
    while !input.fill_buf()?.is_empty() {
        let segments = u32::from_le_bytes(bytes(&mut input)?) as usize;
        let n = u32::from_le_bytes(bytes(&mut input)?) as usize;
        ensure!(
            segments > 0 && segments <= count - first && n >= 2,
            "Invalid NEURON section"
        );
        let mut points: Vec<[f64; 4]> = Vec::new();
        for _ in 0..n {
            let mut p = [0.; 4];
            for x in &mut p {
                *x = f64::from_le_bytes(bytes(&mut input)?);
            }
            ensure!(
                p.iter().all(|x| x.is_finite()) && points.last().is_none_or(|last| last[0] <= p[0]),
                "Invalid section coordinates"
            );
            points.push(p);
        }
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
        first += segments;
    }
    ensure!(first == count && !edges.is_empty(), "Incomplete geometry");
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
pub struct Scene {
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
        let edges = edges(input, count)?;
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
        let base = density
            .into_iter()
            .map(|d| [(19. + 24. * d / (d + 5.)) as u8; 3])
            .collect();
        Ok(Self {
            scale,
            center,
            lines,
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
        for (v, activity) in voltage.iter().zip(&mut self.activity) {
            *activity = self.palette[((v + 80.) * 10.).round().clamp(0., 1320.) as usize];
        }
        self.accum.fill([0.; 4]);
        for line in &self.lines {
            let shade = self.activity[line.index];
            line.stroke(|p, coverage| {
                let w = shade[3] * coverage;
                let dst = &mut self.accum[p];
                dst[3] += w;
                for c in 0..3 {
                    dst[c] += w * shade[c];
                }
            });
        }
        for y in 0..HEIGHT {
            for (x, pixel) in pixels[y * FRAME_WIDTH + OFFSET..][..WIDTH]
                .iter_mut()
                .enumerate()
            {
                let i = y * WIDTH + x;
                let a = self.accum[i];
                let bg = self.base[i];
                *pixel = if a[3] == 0. {
                    bg
                } else {
                    std::array::from_fn(|c| ((0.34 * bg[c] as f32 + a[c]) / (0.34 + a[3])) as u8)
                };
            }
        }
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
