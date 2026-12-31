"""Run against a built Studio binary; uses temporary state and simulated Slurm commands."""
import csv
import json
from package_contract import archive, SPEC
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
from urllib.parse import urlencode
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
    put(data / "column/summary.json", {"materialization_version": 1926,
                                       "internal_directed_pairs": 1, "internal_anatomical_synapses": 3})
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
        "roots": CELLS, "rows": [{"root_id": CELLS[0], "points_um": [[0, 2, 3], [0.4, 2.1, 3]]},
                                 {"root_id": CELLS[1], "points_um": [[1, 2, 3], [0.6, 1.9, 3]]}]})
    with ZipFile(folder / "recordings.npz", "w", ZIP_DEFLATED) as z:
        z.writestr("cell_ids.npy", npy(">u8", (2,), ">2Q", map(int, CELLS)))
        z.writestr("time_ms.npy", npy("<f8", (3,), "<3d", [0, .1, .2]))
        z.writestr("soma_mv.npy", npy("<f4", (2, 3), "<6f", [-65, 10, -70, -63, -64, -65]))
    put(folder / "soma_spikes.json", {CELLS[0]: [.1]})
    with ZipFile(folder / "branch_recordings.npz", "w") as z:
        z.writestr("segment_mv.npy", npy("<f4", (2, 3), "<6f", [-66, 5, -69, -71, -56, 22]))
    put(folder / "propagation.mp4", "video range test")


def fake_slurm(root):
    directory = root / "bin"
    commands = {
        "sinfo": """case "$*" in *--Node*) echo 'n1|neuronsim|up|idle~|0/16/0/16|128000|0|none';;
            *) echo 'up|idle~';; esac""",
        "scontrol": "exit 1",
        "sacct": "exit 1",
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
        launcher = root / "model/adapter.py"
        put(launcher, "def simulate(run): pass\n")
        put(launcher.parent / "cell_no_field.py", "")
        put(launcher.parent / "mechanisms/x86_64/libnrnmech.so", "")
        put(settings, {"engine": str(engine), "state": str(state), "data": {"minnie": str(data)},
            "default_dataset": "minnie",
            "runtime_image":"local/studio@sha256:"+"1"*64,
            "model_runtimes": {"example": {"entrypoint": str(launcher)},
                               "legacy-python": {"launcher": str(launcher), "interface": "python-v1"},
                               "legacy-profile": {"launcher": str(launcher)},
                               "marks-model": {"launcher": str(launcher)},
                               "profile-example": {"entrypoint": "studio/morphology_model.py", "profile": str(launcher)}},
            "scheduler": "slurm", "max_threads": 32, "example": {"experiment":{"model":"hh","threads":2}}, "slurm_namespace": "contract-test",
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
            registered = call("/api/catalog/models", {"runtime": "example", "name": "Example",
                                                      "revision": "1"}, status=201)
            custom = {**spec, "model": registered["id"]}
            listed = next(m for m in call("/api/catalog")["models"] if m["id"] == custom["model"])
            assert listed["available"] and not listed["branch_voltage"]
            call("/api/estimate", {**custom, "propagation_video": True}, status=400)
            assert call("/api/estimate", custom)["outgoing_cut"] == 3
            assert call("/api/estimate", spec)["outgoing_cut"] == 3
            call("/api/estimate", spec, headers={"Origin": "https://different.example"}, status=403)
            call("/api/estimate", {**spec, "threads": 2}, status=400)
            fallback = call("/api/catalog")["experiment_defaults"]["minnie"]["model"]
            mark = call("/api/catalog/models", {"runtime": "marks-model", "name": "Mark", "revision": "1"}, status=201)
            catalog = call("/api/catalog")
            assert all(d["model"] == mark["id"] for d in catalog["experiment_defaults"].values())
            assert catalog["example"]["experiment"]["model"] == "hh"
            assert all(d["simulation_temperature_c"] == 37 for d in catalog["experiment_defaults"].values())
            call("/api/catalog/models/" + mark["id"], {"archived": True})
            assert call("/api/catalog")["experiment_defaults"]["minnie"]["model"] == fallback
            call("/api/catalog/models/" + mark["id"], {"archived": False})
            assert call("/api/catalog")["experiment_defaults"]["minnie"]["model"] == mark["id"]
            by_runtime = {m["runtime"]: m for m in catalog["models"]}
            assert by_runtime["published"]["cable_settings"] and by_runtime["published"]["simulation_temperature"]
            assert by_runtime["hh"]["simulation_temperature"] and not by_runtime["hh"]["cable_settings"]
            assert not by_runtime["lif"]["simulation_temperature"] and not by_runtime["lif"]["cable_settings"]
            cable = {**spec, "model": "hh-multicompartment", "compartment_grid": "full_d_lambda", "simulation_temperature_c": 6.3}
            assert by_runtime["marks-model"]["extracellular_field"]
            assert by_runtime["published"]["extracellular_field"]
            assert by_runtime["hh-multicompartment"]["extracellular_field"]
            assert not by_runtime["lif"]["extracellular_field"] and not by_runtime["hh"]["extracellular_field"]
            field = {**cable, "stimulate": [], "amplitude": 0, "field_v_m": [0, -2, 1]}
            assert "field" in call("/api/estimate", field)["job_name"]
            assert call("/api/estimate", {**field, "threads": 16})["layout"]["total_cpus"] == 1
            parallel = {**field, "simulate": CELLS, "execution": {"mode": "auto", "total_cpus": 16}}
            expected = dict(mode="auto", nodes=1, ranks=2, threads_per_rank=1, total_cpus=2)
            assert call("/api/estimate", parallel)["layout"] == expected
            full = {**cable, "simulate": CELLS, "execution": parallel["execution"]}
            assert call("/api/estimate", full)["layout"] == expected
            assert call("/api/sweeps/estimate", {"experiment": parallel, "axes": {"weight": [0.01, 0.02]}})["layout"] == expected
            for request in [{"mode": "manual", "ranks": 1, "threads_per_rank": 2},
                            {"mode": "manual", "ranks": 3, "threads_per_rank": 1},
                            {"total_cpus": 33}, {"nodes": 2}]:
                call("/api/estimate", {**parallel, "execution": request}, status=400)
            call("/api/estimate", {**custom, "execution": {"mode": "auto"}}, status=400)
            assert call("/api/estimate", {**parallel, "field_v_m": [0, 0, 0]})["layout"] == expected
            combined = {**parallel, "stimulate": CELLS[:1], "amplitude": 1, "field_onset": 0.5, "field_pulse": 4}
            assert call("/api/estimate", combined)["layout"] == expected
            assert call("/api/sweeps/estimate", {"experiment": combined, "axes": {
                "amplitude": [0, 1], "field_onset": [0, 1], "field_pulse": [2, 3]}})["layout"] == expected
            for invalid in [{"field_onset": -1}, {"field_onset": 8}, {"field_pulse": 0},
                            {"field_v_m": None}, {"stimulate": [], "amplitude": 0}, {"pulse": 11}]:
                call("/api/estimate", {**combined, **invalid}, status=400)
            for invalid in [{"field_v_m": [0, 0, 1001]}, {"field_v_m": [1, 2]},
                            {"amplitude": 1}, {"stimulate": CELLS[:1]}, {"model": "lif"}]:
                call("/api/estimate", {**field, **invalid}, status=400)
            assert "6.3 °C" in call("/api/estimate", cable)["job_name"]
            call("/api/estimate", {**cable, "compartments_per_cell": 2708}, status=400)
            call("/api/estimate", {**cable, "simulation_temperature_c": 51}, status=400)
            call("/api/estimate", {**cable, "compartment_grid": "invalid"}, status=400)
            call("/api/estimate", {**cable, "model": "hh"}, status=400)
            call("/api/estimate", {**spec, "model": "hh", "simulation_temperature_c": 12})
            call("/api/estimate", {**spec, "simulation_temperature_c": 12}, status=400)
            call("/api/estimate", {**custom, "simulation_temperature_c": 12}, status=400)
            inventory = call("/api/catalog/manage")
            entries = {r["id"]: r for r in inventory["runtimes"]}
            for key in ("hh", "lif", "published", "hh-multicompartment", "example", "legacy-python", "legacy-profile", "profile-example"):
                assert entries[key]["interface"] == "python-v1"
            assert entries["legacy-python"]["entrypoint"] == entries["example"]["entrypoint"] == str(launcher)
            assert entries["legacy-profile"]["entrypoint"] == entries["profile-example"]["entrypoint"] == "studio/morphology_model.py"
            assert entries["profile-example"]["profile_file"] == entries["legacy-profile"]["profile_file"] == launcher.name
            for runtime in inventory["runtimes"]:
                steps = [x["file"] for x in runtime["launch_steps"]]
                assert [x["label"] for x in runtime["launch_steps"]] == [
                    "Submit job", "Slurm batch script", "Studio worker", "Model entry point"]
                entry = runtime["launch_steps"][-1]
                if entry["available"]:
                    query = urlencode({"scope":entry["scope"], "file":entry["file"]})
                    assert "def simulate(" in call(f"/api/catalog/runtimes/{runtime['id']}/source?{query}")["source"]
                assert steps[:3] == ["tools/slurm/jobs.py", "tools/slurm/neuronsim.sbatch", "studio/engine.py"]
            route = "/api/catalog/runtimes/hh/source?scope=launch&file="
            assert "srun " in call(route + "tools/slurm/neuronsim.sbatch")["source"]
            call(route + "studio/morphology_model.py", status=404)
            call(route + "../Cargo.toml", status=404)
            assert catalog["max_threads"] == 32 and catalog["experiment_defaults"]["minnie"]["threads"] == 16
            assert catalog["default_dataset"] == "minnie"
            assert catalog["datasets"][0]["revision"] == "MICrONS materialization v1926"
            assert catalog["example"]["experiment"]["threads"] == 16
            call("/api/sweeps", {"experiment": {**spec, "model":"hh"}, "axes":{"threads":[1,2]}}, status=400)
            call("/api/estimate", {**spec, "model":"hh", "threads":24})
            call("/api/estimate", {**spec, "dt_ms":0.017}, status=400)
            call("/api/estimate", {**custom, "dt_ms":0.0125}, status=400)
            sweep = call("/api/sweeps", {"experiment": {**spec, "dt_ms":0.0125}, "axes": {"amplitude": [1, 2]}}, status=201)
            a, b = sweep["runs"]
            run = "/api/runs/" + a
            assert call(run + "/status")["state"] == "PENDING"
            manifest = json.loads((state / a / "manifest.json").read_text())
            assert manifest["dt_ms"] == manifest["experiment"]["dt_ms"] == 0.0125
            assert manifest["record_interval_ms"] == 0.1
            receipt = json.loads((state / a / "slurm/job.json").read_text())
            assert receipt["namespace"] == "contract-test"
            assert call(run + "/cancel", {})["state"] == "CANCELLED"
            put(scheduler_state, "PENDING|Resources\n")
            retry = call(run + "/retry", {}, status=201)
            assert retry["retry_of"] == a and retry["sweep"]["attempt"] == 2
            call(run + "/retry", {}, status=400)
            full = call("/api/runs")
            assert {r["id"] for r in full} == {a, b, retry["id"]}
            rows = call("/api/runs?summary=1")
            assert [r["id"] for r in rows] == [r["id"] for r in full]
            for row, original in zip(rows, full):
                assert "simulate" not in row["experiment"]
                assert row["cell_count"] == len(original["experiment"]["simulate"])
                for key in ("sweep", "latest_attempt", "state", "retryable"):
                    assert row[key] == original[key]
            assert call(run + "/status")["experiment"] == manifest["experiment"]
            assert "simulation_temperature_c" not in manifest["experiment"]  # LIF
            for values, expected in [({}, 37), ({"simulation_temperature_c": None}, None),
                                     ({"simulation_temperature_c": 0}, 0)]:
                trial = call("/api/runs", {**spec, "model": mark["id"], **values}, status=201)
                saved = json.loads((state / trial["id"] / "manifest.json").read_text())
                assert saved["experiment"].get("simulation_temperature_c") == expected
            page_url = "/api/runs?summary=1&dataset=minnie&limit=2"
            first = call(page_url)
            assert len(first["runs"]) == 2 and first["next"]
            assert call(page_url.replace("minnie", "other")) == {"runs": [], "next": None}
            call(page_url + "&after=missing", status=400)
            call("/api/runs?limit=0", status=400)
            cable_run = call("/api/runs", cable, status=201)
            second = call(page_url + "&after=" + first["next"])
            assert second["next"] is None and len(second["runs"]) == 4
            assert {r["id"] for r in second["runs"] if "sweep" in r} == {a, b, retry["id"]}
            assert len({r["id"] for r in first["runs"] + second["runs"]} - {cable_run["id"]}) == 6
            cable_manifest = json.loads((state / cable_run["id"] / "manifest.json").read_text())
            assert cable_manifest["experiment"]["compartment_grid"] == "full_d_lambda"
            assert cable_manifest["experiment"]["simulation_temperature_c"] == 6.3
            submitted = call("/api/runs", custom, status=201)
            snapshot = call("/api/runs/" + submitted["id"] + "/manifest.json")
            if isinstance(snapshot, bytes):
                snapshot = json.loads(snapshot)
            assert snapshot["model_interface"] == "python-v1" and snapshot["model_entrypoint"] == str(launcher)
            assert str(launcher) in snapshot["model_sha256"]
            assert str(ROOT / "studio/model_api.py") in snapshot["code_sha256"]
            imported = call("/api/catalog/import-runtime", archive({"studio-runtime.json": SPEC,
                "src/model.py":"def simulate(run): pass","mechanisms/t.mod":"NEURON { SUFFIX t }"}), status=201)
            managed = call("/api/catalog/manage")
            item = next(r for r in managed["runtimes"] if r["id"] == imported["runtime"])
            assert item["available"] and "src/model.py" in item["sources"]
            assert call("/api/catalog/runtimes/"+item["id"]+"/source?file=src/model.py")["source"].startswith("def simulate")
            imported_run = call("/api/runs", {**spec,"model":imported["id"]},status=201)
            pinned = json.loads((state / imported_run["id"] / "manifest.json").read_text())
            assert pinned["model_entrypoint"] == pinned["package"]["entrypoint"]
            assert pinned["package"]["mechanism_digest"] and len(pinned["package"]["revision"]) == 64
            assert not (state/"mechanism-cache").exists()

            # A completed job can age out before the browser ever polls it.
            for job, timing in [(cable_run, "execution.json"), (submitted, "timing.json")]:
                base = state / job["id"]
                status = "/api/runs/" + job["id"] + "/status"
                results = base / "slurm/results"
                replay_fixture(results / "long_protocol")
                put(scheduler_state, "")
                assert call(status)["state"] == "UNKNOWN"
                put(results / timing, {"elapsed_seconds": 45.25})
                put(scheduler_state, "RUNNING|None\n")
                assert call(status)["state"] == "RUNNING"
                put(scheduler_state, "")
                recovered = call(status)
                assert recovered["state"] == "COMPLETED" and recovered["job_id"] == "1234"
                assert json.loads((base / "state.json").read_text())["state"] == "COMPLETED"
                assert call("/api/runs/" + job["id"] + "/overview")["ids"] == CELLS
            failed = state / imported_run["id"] / "slurm/results"
            replay_fixture(failed / "long_protocol")
            put(failed / "execution.json", {"elapsed_seconds": 12})
            put(scheduler_state, "FAILED|NonZeroExitCode\n")
            assert call("/api/runs/" + imported_run["id"] + "/status")["state"] == "FAILED"
            with urlopen(origin + "/api/runs/ref/soma_voltage.csv?cell=" + CELLS[0]) as response:
                assert response.headers.get_content_type() == "text/csv"
                assert response.headers.get_filename() == "soma_voltage.csv"
                rows = list(csv.reader(response.read().decode().splitlines()))
            assert rows[0] == ["time_ms", *(f"soma_{cell}_mV" for cell in CELLS)]
            assert [list(map(float, row)) for row in rows[1:]] == [
                [0, -65, -63], [.1, 10, -64], [.2, -70, -65]]
            assert not (folder / "soma_voltage.csv").exists()
            overview = call("/api/runs/ref/overview")
            assert overview["ids"] == CELLS and overview["soma_csv"]
            trace = call("/api/runs/ref/trace?cell=" + CELLS[0])
            assert trace["v"] == [-65, 10, -70] and trace["spikes"] == [.1]
            frames = call("/api/runs/ref/frames?count=2&t=0.1&cell=" + CELLS[0])
            assert frames["branch"] == [[5], [-69]] and frames["recent_spikes"] == [CELLS[:1], CELLS[:1]]
            assert call("/api/runs/ref/overview")["branch_segments"] == 2
            assert len(call("/api/runs/ref/geometry?branches=all")) == 2
            assert call("/api/runs/ref/frames?count=2&t=0.1&branches=all")["branch"] == [[5,-56], [-69,22]]
            assert call("/api/runs/ref/propagation.mp4", headers={"Range": "bytes=0-4"}, status=206) == b"video"
            print("Passed indexed dataset, Slurm sweep lifecycle, legacy NPZ, branch replay and HTTP checks.")
        finally:
            process.terminate()
            process.wait(timeout=5)


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).resolve())
