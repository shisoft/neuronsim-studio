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
