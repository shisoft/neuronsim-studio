use super::scene::*;
use ab_glyph::{Font, FontArc, PxScale, ScaleFont, point};
use anyhow::{Context, Result};
use std::path::PathBuf;

fn pixel(pixels: &mut [Rgb], x: i32, y: i32) -> Option<&mut Rgb> {
    if x < 0 || x >= FRAME_WIDTH as i32 || y < 0 {
        return None;
    }
    pixels.get_mut(y as usize * FRAME_WIDTH + x as usize)
}
pub fn marker(pixels: &mut [Rgb], pos: [i32; 2], r: i32, diamond: bool, color: Rgb) {
    for dy in -r..=r {
        for dx in -r..=r {
            let inside = if diamond {
                dx.abs() + dy.abs() <= r
            } else {
                dx * dx + dy * dy <= r * r
            };
            if inside
                && let Some(p) = pixel(pixels, pos[0].saturating_add(dx), pos[1].saturating_add(dy))
            {
                *p = color;
            }
        }
    }
}
fn label(
    pixels: &mut [Rgb],
    font: &FontArc,
    s: &str,
    x: f32,
    baseline: f32,
    center: bool,
    color: Rgb,
) {
    let scale = PxScale::from(19.);
    let f = font.as_scaled(scale);
    let width: f32 = s.chars().map(|c| f.h_advance(f.glyph_id(c))).sum();
    let mut x = if center { x - width / 2. } else { x };
    for ch in s.chars() {
        let id = f.glyph_id(ch);
        if let Some(g) = font.outline_glyph(id.with_scale_and_position(scale, point(x, baseline))) {
            let b = g.px_bounds();
            g.draw(|i, j, a| {
                if let Some(p) = pixel(pixels, b.min.x as i32 + i as i32, b.min.y as i32 + j as i32)
                {
                    for k in 0..3 {
                        p[k] = (p[k] as f32 * (1. - a) + color[k] as f32 * a).round() as u8;
                    }
                }
            });
        }
        x += f.h_advance(id);
    }
}
pub fn load_font() -> Result<FontArc> {
    let file = std::env::var_os("NEURONSIM_VIDEO_FONT")
        .map(PathBuf::from)
        .unwrap_or_else(|| "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf".into());
    let font = FontArc::try_from_vec(
        std::fs::read(&file).with_context(|| format!("Reading legend font {}", file.display()))?,
    )?;
    Ok(font)
}
pub struct Legend {
    pub background: Vec<Rgb>,
    scale_pixels: Vec<(usize, Rgb)>,
}
impl Legend {
    pub fn new(scale: f32) -> Result<Self> {
        let font = load_font()?;
        let mut bg = vec![[19; 3]; FRAME_WIDTH * FRAME_HEIGHT];
        for (branch, y, title, ticks) in [
            (true, 812, "Branch Vm (mV)", &[-80, -65, -55, 0, 52][..]),
            (false, 854, "Soma (mV)", &[-85, -40, 0, 30][..]),
        ] {
            let min = ticks[0] as f32;
            let span = *ticks.last().unwrap() as f32 - min;
            label(
                &mut bg,
                &font,
                title,
                80.,
                y as f32 + 12.,
                false,
                [225, 237, 251],
            );
            for x in 0..456 {
                let mv = min + span * x as f32 / 455.;
                let c = if branch {
                    let c = shade(mv);
                    std::array::from_fn(|k| c[k].round() as u8)
                } else {
                    gray(mv)
                };
                for row in y..y + 12 {
                    bg[row * FRAME_WIDTH + 272 + x] = c;
                }
            }
            for &tick in ticks {
                let x = 272. + 455. * (tick as f32 - min) / span;
                let text = if tick == 0 {
                    "0".to_string()
                } else {
                    format!("{tick:+}")
                };
                label(
                    &mut bg,
                    &font,
                    &text,
                    x,
                    y as f32 + 30.,
                    true,
                    [166, 184, 207],
                );
            }
        }
        for (y, name, diamond) in [(818, "Spike", false), (860, "Stimulus cell", true)] {
            marker(&mut bg, [794, y], 5, diamond, [204; 3]);
            label(
                &mut bg,
                &font,
                name,
                809.,
                y as f32 + 6.,
                false,
                [210, 223, 237],
            );
        }
        let length = [250, 100, 50, 20, 10]
            .into_iter()
            .find(|&n| n as f32 * scale <= 230.)
            .unwrap_or(5);
        let x = (OFFSET + WIDTH - 35) as f32;
        let y = HEIGHT - 28;
        let start = (x - length as f32 * scale).round().max(0.) as usize;
        let color = [215, 232, 251];
        for row in [y, y + 1] {
            bg[row * FRAME_WIDTH + start..=row * FRAME_WIDTH + x as usize].fill(color);
        }
        label(
            &mut bg,
            &font,
            &format!("{length} microns"),
            (x + start as f32) / 2.,
            y as f32 - 6.,
            true,
            color,
        );
        let scale_pixels = bg[..HEIGHT * FRAME_WIDTH]
            .iter()
            .copied()
            .enumerate()
            .filter(|(_, p)| *p != [19; 3])
            .collect();
        Ok(Self {
            background: bg,
            scale_pixels,
        })
    }
    pub fn draw_scale(&self, pixels: &mut [Rgb]) {
        for &(i, c) in &self.scale_pixels {
            pixels[i] = c;
        }
    }
}

/// The field replaces the stimulus-cell key in the lower legend.
pub struct FieldIndicator {
    active: Vec<(usize, Rgb)>,
    inactive: Vec<(usize, Rgb)>,
}

impl FieldIndicator {
    pub fn new(vector: [f32; 3]) -> Result<Self> {
        let font = load_font()?;
        let strength = vector[0].hypot(vector[1]).hypot(vector[2]);
        anyhow::ensure!(strength.is_finite(), "Invalid field");
        let [x, y] = project(vector);
        let depth = 0.27f32.cos() * vector[2] - 0.27f32.sin() * vector[0];
        let build = |on: bool| {
            let on = on && strength > 0.;
            let color = if on { [255, 207, 99] } else { [146, 164, 184] };
            let mut pixels = vec![[19; 3]; FRAME_WIDTH * FRAME_HEIGHT];
            let center = [794, 860];
            let mut line = |a: [f32; 2], b: [f32; 2]| {
                for step in 0..=40 {
                    let t = step as f32 / 40.;
                    let pos = std::array::from_fn(|i| {
                        center[i] + (a[i] + (b[i] - a[i]) * t).round() as i32
                    });
                    marker(&mut pixels, pos, 1, false, color);
                }
            };
            if depth.abs() > strength * 0.995 {
                marker(&mut pixels, center, 11, false, color);
                marker(&mut pixels, center, 9, false, [19; 3]);
                if depth > 0. {
                    for sign in [-1, 1] {
                        for i in -4..=4 {
                            marker(
                                &mut pixels,
                                [center[0] + i, center[1] + sign * i],
                                1,
                                false,
                                color,
                            );
                        }
                    }
                } else {
                    marker(&mut pixels, center, 3, false, color);
                }
            } else if strength > 0. {
                let length = x.hypot(y);
                let (u, v) = (x / length, y / length);
                let tip = [15. * u, 15. * v];
                line([-tip[0], -tip[1]], tip);
                for side in [-6., 6.] {
                    line(tip, [7. * u - side * v, 7. * v + side * u]);
                }
            }
            let text = if strength == 0. {
                "0 V/m (Control)".to_owned()
            } else {
                let status = if on { "On" } else { "Off" };
                format!("E {status} · {strength:.3} V/m")
            };
            label(
                &mut pixels,
                &font,
                &text,
                820.,
                866.,
                false,
                color,
            );
            pixels
                .into_iter()
                .enumerate()
                .filter(|(_, c)| *c != [19; 3])
                .collect()
        };
        Ok(Self {
            active: build(true),
            inactive: build(false),
        })
    }

    pub fn draw(&self, pixels: &mut [Rgb], on: bool) {
        for row in 842..880 {
            pixels[row * FRAME_WIDTH + 770..row * FRAME_WIDTH + 1080].fill([19; 3]);
        }
        for &(i, color) in if on { &self.active } else { &self.inactive } {
            pixels[i] = color;
        }
    }
}
