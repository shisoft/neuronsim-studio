//! Convert NEURON arc coordinates into the polylines paired with recorded voltage rows.
use anyhow::{ensure, Context, Result};
use pyo3::prelude::*;
use serde::Serialize;
use std::{
    io::{BufWriter, Write},
    path::PathBuf,
};

type Vertex = [f64; 4]; // distance along section, then x/y/z in micrometers
type ProbeSection = (String, String, PyObject, Vec<f64>);

fn interpolate(vertices: &[Vertex], arc: f64) -> [f64; 3] {
    let next = vertices.partition_point(|p| p[0] <= arc);
    let lo = vertices[next.saturating_sub(1)];
    if next == 0 || next == vertices.len() || lo[0] == arc {
        return [lo[1], lo[2], lo[3]];
    }
    let hi = vertices[next];
    std::array::from_fn(|axis| {
        let i = axis + 1;
        let slope = (hi[i] - lo[i]) / (hi[0] - lo[0]);
        lo[i] + slope * (arc - lo[0])
    })
}

fn polyline(vertices: &[Vertex], segment: usize, count: usize) -> Vec<[f64; 3]> {
    let length = vertices.last().unwrap()[0];
    let low = segment as f64 / count as f64 * length;
    let high = (segment + 1) as f64 / count as f64 * length;
    let start = vertices.partition_point(|p| p[0] <= low);
    let end = vertices.partition_point(|p| p[0] < high);
    std::iter::once(low)
        .chain(vertices[start..end].iter().map(|p| p[0]))
        .chain(std::iter::once(high))
        .map(|arc| interpolate(vertices, arc))
        .collect()
}

#[derive(Serialize)]
struct Row<'a> {
    root_id: &'a str,
    section: &'a str,
    x: f64,
    points_um: Vec<[f64; 3]>,
}

#[pyfunction]
pub fn write_probe_geometry(
    py: Python<'_>,
    path: PathBuf,
    roots: Vec<String>,
    sections: Vec<ProbeSection>,
) -> Result<()> {
    let mut file =
        tempfile::NamedTempFile::new_in(path.parent().context("Missing geometry directory")?)?;
    {
        let mut writer = BufWriter::new(file.as_file_mut());
        writer.write_all(b"{\"roots\":")?;
        serde_json::to_writer(&mut writer, &roots)?;
        writer.write_all(br#","units":"um","recording":"Actual per-segment membrane voltage; imported 3D cable polylines","rows":["#)?;
        let mut first = true;
        for (root, name, section, centers) in sections {
            let section = section.bind(py);
            let n: usize = section.call_method0("n3d")?.extract()?;
            let nseg: usize = section.getattr("nseg")?.extract()?;
            ensure!(
                n >= 2 && nseg > 0 && centers.len() == nseg,
                "Invalid probe geometry in {root}/{name}"
            );
            let mut vertices = Vec::<Vertex>::with_capacity(n);
            for i in 0..n {
                let mut vertex = [0.; 4];
                for (coordinate, attr) in vertex.iter_mut().zip(["arc3d", "x3d", "y3d", "z3d"]) {
                    *coordinate = section.call_method1(attr, (i,))?.extract::<f64>()?;
                }
                ensure!(
                    vertex.iter().all(|x| x.is_finite())
                        && vertices.last().is_none_or(|p| p[0] <= vertex[0]),
                    "Invalid probe vertex in {root}/{name}"
                );
                vertices.push(vertex);
            }
            ensure!(
                vertices[n - 1][0] > 0.,
                "Zero-length probe section in {root}/{name}"
            );
            for (i, x) in centers.into_iter().enumerate() {
                if !first {
                    writer.write_all(b",")?;
                }
                first = false;
                serde_json::to_writer(
                    &mut writer,
                    &Row {
                        root_id: &root,
                        section: &name,
                        x,
                        points_um: polyline(&vertices, i, nseg),
                    },
                )?;
            }
        }
        writer.write_all(b"]}\n")?;
        writer.flush()?;
    }
    file.persist(path)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserves_bends_and_shared_boundaries() {
        let vertices = [[0., 0., 0., 0.], [1., 1., 0., 0.], [5., 1., 4., 0.]];
        assert_eq!(
            polyline(&vertices, 0, 2),
            [[0., 0., 0.], [1., 0., 0.], [1., 1.5, 0.]]
        );
        assert_eq!(polyline(&vertices, 1, 2), [[1., 1.5, 0.], [1., 4., 0.]]);
    }
}
