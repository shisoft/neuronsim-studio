"""Run against a built Studio binary; uses temporary state and simulated Slurm commands."""
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
CELLS = ["864691136580085012", "864691136580085013"]


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def fixture(root):
    data = root / "minnie"
    put(data / "column/nodes.csv", "root_id,manual_cell_type,ei_class,x_um,y_um,z_um\n"
        + "".join(f"{cell},L4,E,{i},2,3\n" for i, cell in enumerate(CELLS)))
    put(data / "column/edges.csv", "pre_pt_root_id,post_pt_root_id,n_syn\n" + ",".join(CELLS) + ",3\n")
    put(data / "column/summary.json", {"internal_directed_pairs": 1, "internal_anatomical_synapses": 3})
    put(data / "reconstructions/manifest.json", {"records": [{"root_id": cell} for cell in CELLS]})
    for cell in CELLS:
        put(data / f"reconstructions/swc/{cell}.swc", "1 1 0 0 0 1 -1\n2 3 0 2 3 1 1\n")
    index = data / ".studio-index/dataset.sqlite3"
    index.parent.mkdir()
    with sqlite3.connect(index) as db:
        db.executescript("""
            PRAGMA user_version=1;
            CREATE TABLE cells(cell_key INTEGER PRIMARY KEY, root_id TEXT);
            CREATE TABLE edges(pre_key INTEGER, post_key INTEGER, n_syn INTEGER);
            INSERT INTO edges VALUES (0,1,3);
        """)
        db.executemany("INSERT INTO cells VALUES (?,?)", enumerate(CELLS))
    engine = root / "engine"
    put(engine / "neuronsim/__init__.py", "")
    python = engine / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    return data, engine


def npy(dtype, shape, fmt, values):
    header = repr({"descr": dtype, "fortran_order": False, "shape": shape}).encode()
    header += b" " * ((-11 - len(header)) % 64) + b"\n"
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header + struct.pack(fmt, *values)


def replay_fixture(folder):
    put(folder / "summary.json", {"stimulus": {"onset_ms": 0}})
    put(folder.parent / "branch_geometry.json", {
        "roots": CELLS[:1], "rows": [{"root_id": CELLS[0], "points_um": [[0, 0, 0], [1, 1, 1]]}]})
    with ZipFile(folder / "recordings.npz", "w", ZIP_DEFLATED) as z:
        z.writestr("cell_ids.npy", npy(">u8", (2,), ">2Q", map(int, CELLS)))
        z.writestr("time_ms.npy", npy("<f8", (3,), "<3d", [0, .1, .2]))
        z.writestr("soma_mv.npy", npy("<f4", (2, 3), "<6f", [-65, 10, -70, -63, -64, -65]))
    put(folder / "soma_spikes.json", {CELLS[0]: [.1]})
    with ZipFile(folder / "branch_recordings.npz", "w") as z:
        z.writestr("segment_mv.npy", npy("<f4", (1, 3), "<3f", [-66, 5, -69]))
    put(folder / "propagation.mp4", "video range test")


def fake_slurm(root):
    directory = root / "bin"
    commands = {
        "sinfo": """case "$*" in *--Node*) echo 'n1|neuronsim|up|idle~|0/16/0/16|128000|0|none';;
            *) echo 'up|idle~';; esac""",
        "sbatch": """echo '1234'""",
        "squeue": """cat "$SCHEDULER_STATE" """,
        "scancel": """echo 'CANCELLED|None' > "$SCHEDULER_STATE" """,
    }
    for name, command in commands.items():
        path = directory / name
        put(path, "#!/bin/sh\n" + command + "\n")
        path.chmod(0o755)
    return directory


def exercise(binary):
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        data, engine = fixture(root)
        folder = root / "reference/results"
        replay_fixture(folder)
        state = root / "state"
        settings = root / "config.json"
        put(settings, {"engine": str(engine), "state": str(state), "data": {"minnie": str(data)},
            "scheduler": "slurm", "max_threads": 16, "slurm_namespace": "contract-test",
            "reference_runs": {"ref": {"dataset": "minnie", "model": "hh", "path": str(folder)}}})
        scheduler_state = root / "scheduler_state"
        put(scheduler_state, "PENDING|Resources\n")
        commands = fake_slurm(root)
        env = {**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"],
               "NEURONSIM_STUDIO_CONFIG": str(settings), "SCHEDULER_STATE": str(scheduler_state)}
        process = subprocess.Popen([binary, "--port", "0"], cwd=ROOT, env=env,
                                   stdout=subprocess.PIPE, text=True)
        try:
            origin = process.stdout.readline().strip().split()[-1]

            def call(path, body=None, *, status=200, headers=None):
                request = Request(origin + path, headers={"Content-Type": "application/json", **(headers or {})},
                                  data=json.dumps(body).encode() if body is not None else None)
                try:
                    response = urlopen(request, timeout=15)
                except HTTPError as exc:
                    response = exc
                with response:
                    payload = response.read()
                    assert response.status == status, (path, response.status, payload[:512])
                    return json.loads(payload) if response.headers.get_content_type() == "application/json" else payload

            node = call("/api/compute/status?resources=1")["nodes"][0]
            assert node["status"] == "standby" and node["cpus"] == 16
            cells = call("/api/datasets/minnie")["cells"]
            assert cells[0]["outgoing"] == cells[1]["incoming"] == 3
            assert call("/api/datasets/minnie/" + CELLS[0])["outgoing"][0]["id"] == CELLS[1]
            spec = dict(dataset="minnie", model="lif", simulate=CELLS[:1], stimulate=CELLS[:1],
                        branches=[], threads=1, duration=10, onset=0, pulse=1, amplitude=1, weight=.01)
            assert call("/api/estimate", spec)["outgoing_cut"] == 3
            call("/api/estimate", spec, headers={"Origin": "https://different.example"}, status=403)
            call("/api/estimate", {**spec, "threads": 2}, status=400)
            sweep = call("/api/sweeps", {"experiment": spec, "axes": {"amplitude": [1, 2]}}, status=201)
            a, b = sweep["runs"]
            run = "/api/runs/" + a
            assert call(run + "/status")["state"] == "PENDING"
            receipt = json.loads((state / a / "slurm/job.json").read_text())
            assert receipt["namespace"] == "contract-test"
            assert call(run + "/cancel", {})["state"] == "CANCELLED"
            put(scheduler_state, "PENDING|Resources\n")
            retry = call(run + "/retry", {}, status=201)
            assert retry["retry_of"] == a and retry["sweep"]["attempt"] == 2
            call(run + "/retry", {}, status=400)
            assert {r["id"] for r in call("/api/runs")} == {a, b, retry["id"]}
            assert call("/api/runs/ref/overview")["ids"] == CELLS
            trace = call("/api/runs/ref/trace?cell=" + CELLS[0])
            assert trace["v"] == [-65, 10, -70] and trace["spikes"] == [.1]
            frames = call("/api/runs/ref/frames?count=2&t=0.1&cell=" + CELLS[0])
            assert frames["branch"] == [[5], [-69]] and frames["recent_spikes"] == [CELLS[:1], CELLS[:1]]
            assert call("/api/runs/ref/propagation.mp4", headers={"Range": "bytes=0-4"}, status=206) == b"video"
            print("Passed indexed dataset, Slurm sweep lifecycle, legacy NPZ, branch replay and HTTP checks.")
        finally:
            process.terminate()
            process.wait(timeout=5)


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).resolve())
