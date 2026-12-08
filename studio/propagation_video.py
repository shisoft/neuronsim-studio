"""Capture and render compartment voltages for a Minnie experiment."""

import json
import math
from pathlib import Path
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory

import numpy as np

FPS = 24
MAX_FRAMES = 1201
VIDEO_FILE = "propagation.mp4"
WIDTH, HEIGHT = 1440, 800
VIDEO_WIDTH, VIDEO_HEIGHT = 1600, 900
CABLE = np.dtype([("ends", "<f4", (6,)), ("compartment", "<u4")])


def frame_samples(times):
    stride = math.ceil((len(times) - 1) / (MAX_FRAMES - 1))
    indices = list(range(0, len(times), stride))
    if indices[-1] != len(times) - 1:
        indices.append(len(times) - 1)
    return np.asarray(indices)


def soma_color(voltage):
    fraction = min(1, max(0, (voltage + 85) / 115))
    shade = round(90 + 155 * fraction)
    return shade, shade, shade


# Absolute voltage, RGB, and brightness for an isolated cable.
BRANCH_STOPS = (
    (-80, (52, 78, 152), .18),
    (-72, (49, 74, 99), .075),
    (-69, (43, 60, 77), .05),
    (-65, (45, 65, 84), .055),
    (-55, (91, 176, 122), .55),
    (0, (204, 206, 97), 1.15),
    (52, (255, 225, 115), 1.5),
)


def branch_palette():
    voltages, colors, weights = zip(*BRANCH_STOPS)
    samples = np.arange(voltages[0], voltages[-1] + .05, .1)
    channels = [np.interp(samples, voltages, c) for c in zip(*colors)]
    return np.column_stack([*channels, np.interp(samples, voltages, weights)]).astype("<f4")


def draw_voltage_legends(draw, font):
    left, width = 272, 456
    palette = branch_palette()
    ticks = (-80, -65, -55, 0, 52)
    def branch_color(value):
        return tuple(palette[round((value - ticks[0]) * 10), :3].round().astype(int))
    for y, label, limits, ticks, color in (
        (812, "Branch Vm (mV)", (ticks[0], ticks[-1]), ticks, branch_color),
        (854, "Soma (mV)", (-85, 30), (-85, -40, 0, 30), soma_color),
    ):
        low, high = limits
        draw.text((80, y + 6), label, font=font, fill="#e1edfb", anchor="lm")
        for x in range(width):
            value = low + (high - low) * x / (width - 1)
            draw.line((left + x, y, left + x, y + 11), fill=color(value))
        for tick in ticks:
            x = left + (width - 1) * (tick - low) / (high - low)
            draw.text((x, y + 15), f"{tick:+d}" if tick else "0", font=font, fill="#a6b8cf", anchor="mt")
    draw.ellipse((790, 814, 798, 822), fill="#ccc")
    draw.text((809, 818), "Spike", font=font, fill="#d2dfed", anchor="lm")
    draw.polygon(((794, 855), (799, 860), (794, 865), (789, 860)), fill="#ccc")
    draw.text((809, 860), "Stimulus cell", font=font, fill="#d2dfed", anchor="lm")


class SomaOverlay:
    def __init__(self, file, frame_times, nodes, transform, stimulus_cells):
        self.frame_times = frame_times
        with np.load(file, allow_pickle=False) as data:
            roots = data["root_ids"]
            self.voltages = data["soma_mv"]
            self.indices = np.searchsorted(data["time_ms"], np.asarray(frame_times) - 1e-8)
            if not np.allclose(data["time_ms"][self.indices], frame_times, rtol=0, atol=1e-7):
                raise RuntimeError("The video and soma recording times disagree")
            index = {root: row for row, root in enumerate(roots)}
            spikes = data["spike_times_ms"]
            self.spike_rows = [index[root] for root in data["spike_root_ids"]]
            self.recent = tuple(zip(np.searchsorted(spikes, np.asarray(frame_times) - 1),
                                    np.searchsorted(spikes, np.asarray(frame_times) + 1e-9, side="right"),
                                    strict=True))
        self.positions = [self.project(nodes[root], transform) for root in roots]
        self.stimulus_rows = {index[root] for root in stimulus_cells if root in index}
        self.palette = [soma_color(value / 100) for value in range(-8500, 3001)]

    @staticmethod
    def project(node, transform):
        scale, mx, my, cosine, sine = transform
        x = 80 + WIDTH / 2 + (cosine * float(node["x_um"]) + sine * float(node["z_um"]) - mx) * scale
        y = HEIGHT / 2 + (float(node["y_um"]) - my) * scale
        return x, y

    def draw(self, canvas, frame, stimulus_active):
        voltage = np.round(self.voltages[:, self.indices[frame]], 2)
        colors = np.clip(np.rint(voltage * 100), -8500, 3000).astype(int) + 8500
        first, end = self.recent[frame]
        spiking = set(self.spike_rows[first:end])
        highlighted = spiking | self.stimulus_rows
        for index, (x, y) in enumerate(self.positions):
            if index not in highlighted:
                canvas.ellipse((x - 1.5, y - 1.5, x + 1.5, y + 1.5), fill=self.palette[colors[index]])
        for index in sorted(highlighted):
            x, y = self.positions[index]
            color = self.palette[colors[index]]
            if index in self.stimulus_rows:
                radius = 5 if stimulus_active or index in spiking else 3
                canvas.polygon(((x, y - radius), (x + radius, y), (x, y + radius), (x - radius, y)),
                               fill=color)
            else:
                canvas.ellipse((x - 3.5, y - 3.5, x + 3.5, y + 3.5), fill=color)


def section_geometry(section, geometry, first):
    xyz = np.array([(section.x3d(i), section.y3d(i), section.z3d(i))
                    for i in range(section.n3d())])
    distances = np.array([section.arc3d(i) for i in range(section.n3d())])
    if len(distances) < 2 or distances[-1] <= 0:
        raise RuntimeError(f"Invalid branch geometry in {section.name()}")
    ends = np.union1d(distances, np.linspace(0, distances[-1], section.nseg + 1))
    points = np.column_stack([np.interp(ends, distances, xyz[:, a]) for a in range(3)])
    centers = (ends[:-1] + ends[1:]) / 2
    compartments = np.minimum(section.nseg - 1, (centers * section.nseg / distances[-1]).astype(int))
    edges = np.empty(len(compartments), dtype=CABLE)
    edges["ends"][:, :3], edges["ends"][:, 3:] = points[:-1], points[1:]
    edges["compartment"] = first + compartments
    edges.tofile(geometry)


class VideoCapture:
    """Wrap psolve calls. Read one frame of native voltages after each sampled step."""

    def __init__(self, h, pc, cells, recording, protocol, settings, work, count):
        self.h, self.pc = h, pc
        self.cells, self.roots = cells, recording.ordered
        interval = settings.dt_ms * settings.record_stride
        self.times = np.arange(round(protocol.duration_ms / interval) + 1) * interval
        self.indices = frame_samples(self.times)
        self.work, self.count = work, count
        self.captured = 0
        self.voltages = None
        self.soma_rows = {}

    def __getattr__(self, name):
        return getattr(self.pc, name)

    def prepare(self):
        required = len(self.indices) * self.count * np.dtype("f4").itemsize
        if required > shutil.disk_usage(self.work).free:
            raise RuntimeError(f"Propagation video needs {required / 2**30:.1f} GiB of free voltage scratch space")
        self.pointers = self.h.PtrVector(self.count)
        self.buffer = self.h.Vector(self.count)
        index = 0
        with (self.work / "cables.bin").open("wb") as geometry:
            for cell_index, root in enumerate(self.roots, 1):
                for name, section in self.cells.section_names[root].items():
                    for position, segment in enumerate(section):
                        self.pointers.pset(index + position, segment._ref_v)
                    if name == "soma_0":
                        self.soma_rows[root] = index + section.nseg // 2
                    section_geometry(section, geometry, index)
                    index += section.nseg
                if cell_index % 250 == 0:
                    print(f"Prepared video geometry for {cell_index:,}/{len(self.roots):,} skeletons", flush=True)
        if index != self.count or self.soma_rows.keys() != set(self.roots):
            raise RuntimeError("The propagation recorder did not cover the simulated network")
        self.voltages = np.lib.format.open_memmap(
            self.work / "voltage.npy", mode="w+", dtype="<f4", shape=(len(self.indices), self.count)
        )

    def psolve(self, stop):
        if not self.captured:
            self.prepare()
        while self.captured < len(self.indices):
            time_ms = self.times[self.indices[self.captured]]
            if time_ms > stop + 1e-8:
                break
            if time_ms > float(self.h.t) + 1e-8:
                self.pc.psolve(float(time_ms))
            if abs(float(self.h.t) - time_ms) > 1e-7:
                raise RuntimeError("Propagation voltage could not be sampled at the requested time")
            self.pointers.gather(self.buffer)
            values = self.buffer.as_numpy()
            if not np.isfinite(values).all():
                raise RuntimeError("The propagation recording contains a nonfinite voltage")
            self.voltages[self.captured] = values
            self.captured += 1
        if stop > float(self.h.t) + 1e-8:
            self.pc.psolve(stop)

    def validate(self, recording_file):
        if self.captured != len(self.indices):
            raise RuntimeError("The propagation recording is incomplete")
        self.voltages.flush()
        with np.load(recording_file, allow_pickle=False) as soma:
            rows = [self.soma_rows[root] for root in soma["root_ids"]]
            expected = soma["soma_mv"][:, self.indices].T.astype(np.float32)
            if not np.array_equal(self.voltages[:, rows], expected):
                raise RuntimeError("Propagation voltages disagree with the independent soma recording")


def install(simulation, output, settings):
    """Schedule video capture around the native single-node protocol."""
    from PIL import ImageFont

    encoder = shutil.which("ffmpeg")
    if not encoder:
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
            encoder = get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            pass
    if not shutil.which("g++") or not encoder:
        raise RuntimeError("Propagation video requires g++ and FFmpeg on the compute node")
    ImageFont.load_default(size=17)

    run = simulation.run_protocol

    def handle_term(signum, _frame):
        raise SystemExit(128 + signum)

    def run_with_video(h, pc, protocol, folder, shared, column, cells, contacts,
                       partition, clamps, recording, branches, first):
        old_signal = signal.signal(signal.SIGTERM, handle_term)
        try:
            with TemporaryDirectory(prefix=".video-", dir=output) as scratch:
                work = Path(scratch)
                capture = VideoCapture(h, pc, cells, recording, protocol, settings, work, shared["segments"])
                try:
                    run(h, capture, protocol, folder, shared, column, cells, contacts,
                        partition, clamps, recording, branches, first)
                    results = folder / protocol.label
                    capture.validate(results / "recordings.npz")
                    print("Studio stage: rendering", flush=True)
                    make_video(work, results, capture, column.lookup, protocol, encoder)
                finally:
                    # Close the file mapping before the temporary directory is removed on NFS.
                    capture.voltages = None
                summary_path = results / "summary.json"
                summary = json.loads(summary_path.read_text())
                summary["propagation_video"] = {
                    "frames": len(capture.indices), "fps": FPS,
                    "frame_times_ms": capture.times[capture.indices].tolist(),
                    "branch_quantity": "absolute_membrane_potential_mv",
                    "branch_color_stops_mv": [stop[0] for stop in BRANCH_STOPS],
                    "recorded_cells": len(capture.roots), "compartments": capture.count,
                }
                summary_path.write_text(json.dumps(summary, indent=2) + "\n")
        finally:
            signal.signal(signal.SIGTERM, old_signal)

    simulation.run_protocol = run_with_video


def make_video(work, results, capture, nodes, protocol, encoder):
    from PIL import Image, ImageDraw, ImageFont

    renderer = work / "render"
    subprocess.run(["g++", "-O3", "-std=c++17", str(Path(__file__).with_suffix(".cpp")),
                    "-o", str(renderer)], check=True)
    video = work / VIDEO_FILE
    canvas_size = (VIDEO_WIDTH, VIDEO_HEIGHT)
    scene_x = 80
    background = Image.new("RGB", canvas_size, "#131313")
    draw = ImageDraw.Draw(background)
    small = ImageFont.load_default(size=17)
    draw_voltage_legends(draw, small)

    onset, end = protocol.onset_ms, protocol.onset_ms + protocol.pulse_ms
    palette_path = work / "branch_palette.bin"
    branch_palette().tofile(palette_path)
    arguments = [str(renderer), str(work / "cables.bin"), str(work / "voltage.npy"),
                 str(capture.count), str(capture.voltages.offset),
                 ",".join(map(str, range(len(capture.indices)))),
                 str(BRANCH_STOPS[0][0]), str(palette_path)]
    render = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    encode = None
    try:
        transform = render.stderr.readline().decode().split()
        if len(transform) != 5:
            raise RuntimeError("Could not project the cable geometry: " + render.stderr.read().decode().strip())
        transform = tuple(map(float, transform))
        scale = transform[0]
        somas = SomaOverlay(results / "recordings.npz", capture.times[capture.indices],
                            nodes, transform, protocol.cells)
        encode = subprocess.Popen(
            [encoder, "-loglevel", "error", "-nostdin", "-y", "-f", "rawvideo", "-pixel_format",
             "rgb24", "-video_size", f"{canvas_size[0]}x{canvas_size[1]}", "-framerate", str(FPS), "-i", "pipe:0", "-an",
             "-c:v", "libx264", "-threads", "4", "-preset", "fast", "-crf", "18", "-pix_fmt",
             "yuv420p", "-movflags", "+faststart", str(video)], stdin=subprocess.PIPE,
        )
        for frame, t in enumerate(capture.times[capture.indices]):
            data = render.stdout.read(WIDTH * HEIGHT * 3)
            if len(data) != WIDTH * HEIGHT * 3:
                raise RuntimeError("The propagation renderer stopped before the last frame")
            image = background.copy()
            image.paste(Image.frombytes("RGB", (WIDTH, HEIGHT), data), (scene_x, 0))
            overlay = ImageDraw.Draw(image)
            somas.draw(overlay, frame, onset <= t < end)
            bx, by = scene_x + WIDTH - 35, HEIGHT - 28
            length = next((n for n in (250, 100, 50, 20, 10) if n * scale <= 230), 5)
            overlay.line((bx - length * scale, by, bx, by), fill="#d7e8fb", width=2)
            overlay.text((bx - length * scale / 2, by - 6), f"{length} microns",
                         font=small, fill="#d7e8fb", anchor="mb")
            encode.stdin.write(image.tobytes())
            if frame % 100 == 0 or frame == len(capture.indices) - 1:
                print(f"Propagation video: {frame + 1}/{len(capture.indices)} frames", flush=True)
        encode.stdin.close()
        render_status, encode_status = render.wait(), encode.wait()
        if render_status or encode_status or not video.stat().st_size:
            raise RuntimeError("The propagation video could not be encoded")
        video.replace(results / VIDEO_FILE)
    finally:
        for process in (render, encode):
            if process is None:
                continue
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in (process.stdout, process.stderr, process.stdin):
                if stream and not stream.closed:
                    stream.close()
