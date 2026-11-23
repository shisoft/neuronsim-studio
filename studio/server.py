"""Loopback HTTP service for the browser workspace."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import shutil
import subprocess
from urllib.parse import parse_qs, urlsplit

from .catalog import ROOT, load_settings, recording
from .jobs import Jobs
from .registry import Registry


def make_handler(settings):
    registry = Registry(settings)
    datasets = registry.datasets
    saved = {key: Path(path) for key, path in settings.get("reference_runs", {}).items()
             if (Path(path) / "summary.json").is_file()}
    jobs = Jobs(settings, registry)

    def folder(key):
        return saved[key] if key in saved else jobs.folder(key)

    class Handler(BaseHTTPRequestHandler):
        def send_json(self, value, status=200):
            data = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def file(self, path, download=False):
            if not path.is_file():
                raise KeyError("File unavailable")
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Cache-Control", "no-cache")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            self.end_headers()
            with path.open("rb") as stream:
                shutil.copyfileobj(stream, self.wfile)

        def do_GET(self):
            self.handle_request(False)

        def do_POST(self):
            self.handle_request(True)

        def handle_request(self, post):
            url = urlsplit(self.path)
            route = url.path.strip("/").split("/")
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            try:
                if post:
                    origin = self.headers.get("Origin")
                    if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                        return self.send_json({"error": "Origin does not match this workspace"}, 403)
                    length = int(self.headers.get("Content-Length", "0"))
                    experiment_request = len(route) == 2 and route[0] == "api" and route[1] in ("estimate", "compartment-default", "runs")
                    limit = 4000000 if experiment_request else 160000
                    if not 0 < length <= limit or self.headers.get_content_type() != "application/json":
                        raise ValueError(f"Expected a JSON request up to {limit // 1000:,} kB")
                    body = json.loads(self.rfile.read(length))
                    if route[:2] == ["api", "catalog"] and len(route) in (3, 4):
                        key = route[3] if len(route) == 4 else None
                        return self.send_json(registry.change(route[2], key, body), 200 if key else 201)
                    if route == ["api", "estimate"]:
                        resolved = jobs.validate(body)
                        return self.send_json({**jobs.estimate(resolved), "job_name": resolved["name"]})
                    if route == ["api", "compartment-default"]:
                        return self.send_json(jobs.native_compartment_defaults(body))
                    if route == ["api", "runs"]:
                        return self.send_json(jobs.launch(body), 201)
                    if len(route) == 4 and route[:2] == ["api", "runs"] and route[3] == "cancel":
                        return self.send_json(jobs.cancel(route[2]))
                    raise KeyError("Endpoint unavailable")

                if url.path in ("/", "/app.js", "/style.css"):
                    return self.file(ROOT / "web" / (url.path[1:] or "index.html"))
                if len(route) == 5 and route[:3] == ["api", "catalog", "runtimes"] and route[4] == "source":
                    return self.send_json({"source": registry.runtime_source(route[3], query.get("file", ""))})
                if route == ["api", "catalog", "manage"]:
                    return self.send_json(registry.listing())
                if route == ["api", "catalog"]:
                    items = registry.listing()
                    return self.send_json({
                        "datasets": [{k: entry[k] for k in ("id", "name", "revision", "kind", "archived")}
                                     for entry in items["datasets"]],
                        "models": items["models"],
                        "references": [{"id": name, "dataset": name.split("-")[0], "model": name.split("-")[1]}
                                       for name in saved],
                        "scheduler": jobs.scheduler, "max_threads": settings.get("max_threads", 16),
                        "experiment_defaults": {kind: jobs.defaults(kind) for kind in ("minnie", "l23")},
                    })
                if len(route) >= 3 and route[:2] == ["api", "datasets"]:
                    data = datasets[route[2]]
                    if len(route) == 3:
                        return self.send_json(data.payload())
                    if len(route) in (4, 5) and route[3] in data.cells:
                        if len(route) == 5 and route[4] == "swc":
                            return self.file(data.swc / f"{route[3]}.swc", True)
                        if len(route) == 5 and route[4] == "synapses":
                            return self.send_json(data.synapses(route[3]))
                        if len(route) == 4:
                            return self.send_json(data.inspect(route[3]))
                if route == ["api", "runs"]:
                    return self.send_json([jobs.info(p.parent.name) for p in
                                           sorted(jobs.root.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime,
                                                  reverse=True)[:50]])
                if len(route) == 4 and route[:2] == ["api", "runs"]:
                    key, operation = route[2:]
                    if operation == "status":
                        return self.send_json(jobs.info(key))
                    if operation == "logs":
                        return self.send_json({"log": jobs.log(key)})
                    if operation == "manifest.json":
                        return self.file(jobs.base(key) / operation, True)
                    output = folder(key)
                    if operation in ("recordings.npz", "summary.json", "branch_recordings.npz"):
                        return self.file(output / operation, True)
                    rec = recording(str(output))
                    root = query.get("cell", "")
                    if operation == "overview":
                        return self.send_json(rec.overview())
                    if operation == "trace":
                        return self.send_json(rec.trace(root, full=query.get("full") == "1"))
                    if operation == "frames":
                        count = max(1, min(100, int(query.get("count", 1))))
                        step = max(1, min(500, int(query.get("step", 1))))
                        return self.send_json(rec.frames(float(query.get("t", 0)), root, count, step))
                    if operation == "geometry":
                        lines = rec.branches[0]["rows"] if rec.branches else []
                        return self.send_json([row["points_um"] for row in lines if row["root_id"] == root])
                raise KeyError("Resource unavailable")
            except KeyError as error:
                self.send_json({"error": str(error).strip("'")}, 404)
            except (ValueError, TypeError, OverflowError) as error:
                self.send_json({"error": str(error)}, 400)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                self.log_error("%s", error)
                self.send_json({"error": "Resource or scheduler unavailable. Check the server log."}, 503)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    options = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", options.port), make_handler(load_settings())) as server:
        print(f"NeuronSim Studio at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
