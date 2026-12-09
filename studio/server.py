"""Loopback HTTP service for the browser workspace."""
import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import mimetypes
from pathlib import Path
import re
import shutil
import subprocess
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from .catalog import ROOT, load_settings, recording
from .jobs import Jobs, SWEEP_LIMIT
from .registry import DATA_KINDS, Registry


def make_handler(settings):
    listen_addresses = settings.get("listen_addresses", ["127.0.0.1"])
    trusted_clients = [IPv4Network("127.0.0.0/8"),
                       *(IPv4Network(network) for network in settings.get("trusted_clients", []))]
    allowed_hosts = {*listen_addresses, "localhost",
                     *(host.lower() for host in settings.get("public_hosts", []))}
    registry = Registry(settings)
    datasets = registry.datasets
    saved, references = {}, []
    for key, reference in settings.get("reference_runs", {}).items():
        if isinstance(reference, dict):
            path = Path(reference["path"])
            details = {name: reference[name] for name in ("dataset", "model", "title") if name in reference}
        else:
            path = Path(reference)
            dataset, _, model = key.rpartition("-")
            details = {"dataset": dataset, "model": model}
        if (path / "summary.json").is_file():
            saved[key] = path
            references.append({"id": key, **details})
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

        def video(self, path):
            if not path.is_file():
                raise KeyError("Video unavailable")
            size = path.stat().st_size
            range_header = self.headers.get("Range")
            start, end = 0, size - 1
            if range_header:
                interval = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", range_header)
                if interval and interval[1]:
                    start = int(interval[1])
                    end = min(end, int(interval[2])) if interval[2] else end
                elif interval and interval[2] and int(interval[2]):
                    start = max(0, size - int(interval[2]))
                else:
                    start = size
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
            self.send_response(206 if range_header else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-cache")
            remaining = end - start + 1
            self.send_header("Content-Length", str(remaining))
            if range_header:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with path.open("rb") as stream:
                stream.seek(start)
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)

        def do_GET(self):
            self.handle_request(False)

        def do_POST(self):
            self.handle_request(True)

        def handle_request(self, post):
            if not any(IPv4Address(self.client_address[0]) in network for network in trusted_clients):
                return self.send_json({"error": "Client is outside the trusted network"}, 403)
            if self.headers.get("Host", "").partition(":")[0].lower() not in allowed_hosts:
                return self.send_json({"error": "Host does not match this workspace"}, 403)
            url = urlsplit(self.path)
            route = url.path.strip("/").split("/")
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            try:
                if post:
                    origin = self.headers.get("Origin")
                    if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                        return self.send_json({"error": "Origin does not match this workspace"}, 403)
                    length = int(self.headers.get("Content-Length", "0"))
                    experiment_request = route in (
                        ["api", "estimate"], ["api", "compartment-default"], ["api", "runs"],
                        ["api", "sweeps"], ["api", "sweeps", "estimate"],
                    )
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
                    if route == ["api", "sweeps"]:
                        return self.send_json(jobs.sweep(body), 201)
                    if route == ["api", "sweeps", "estimate"]:
                        return self.send_json(jobs.estimate_sweep(body))
                    if len(route) == 4 and route[:2] == ["api", "runs"] and route[3] == "cancel":
                        return self.send_json(jobs.cancel(route[2]))
                    if len(route) == 4 and route[:2] == ["api", "runs"] and route[3] == "retry":
                        return self.send_json(jobs.retry(route[2]), 201)
                    raise KeyError("Endpoint unavailable")

                if url.path in ("/", "/app.js", "/style.css"):
                    return self.file(ROOT / "web" / (url.path[1:] or "index.html"))
                if len(route) == 5 and route[:3] == ["api", "catalog", "runtimes"] and route[4] == "source":
                    return self.send_json({"source": registry.runtime_source(route[3], query.get("file", ""))})
                if route == ["api", "catalog", "manage"]:
                    return self.send_json(registry.listing(include_sizes=True))
                if route == ["api", "compute", "status"]:
                    return self.send_json(jobs.compute_status(resources=query.get("resources") == "1"))
                if route == ["api", "catalog"]:
                    items = registry.listing()
                    return self.send_json({
                        "datasets": [{**{k: entry[k] for k in ("id", "name", "revision", "kind", "archived")},
                                      "hidden": entry.get("hidden", False)} for entry in items["datasets"]],
                        "models": items["models"],
                        "references": references,
                        **jobs.compute_status(),
                        "max_threads": settings.get("max_threads", 16),
                        "sweep_limit": SWEEP_LIMIT,
                        "experiment_defaults": {kind: jobs.defaults(kind) for kind in DATA_KINDS},
                        "example": settings.get("example"),
                    })
                if len(route) >= 3 and route[:2] == ["api", "datasets"]:
                    data = datasets[route[2]]
                    if len(route) == 3:
                        return self.send_json(data.payload())
                    if route[3:] == ["skeleton-outlines"]:
                        roots = query.get("ids", "").split(",")
                        if len(roots) > 32:
                            raise ValueError("At most 32 skeleton outlines per request")
                        return self.send_json([data.skeleton_outline(root) for root in roots])
                    if len(route) in (4, 5) and route[3] in data.cells:
                        if len(route) == 5 and route[4] == "swc":
                            return self.file(data.swc / f"{route[3]}.swc", True)
                        if len(route) == 5 and route[4] == "synapses":
                            return self.send_json(data.synapses(route[3]))
                        if len(route) == 4:
                            return self.send_json(data.inspect(route[3]))
                if route == ["api", "runs"]:
                    return self.send_json(jobs.listing())
                if len(route) == 4 and route[:2] == ["api", "runs"]:
                    key, operation = route[2:]
                    if operation == "status":
                        return self.send_json(jobs.info(key))
                    if operation == "logs":
                        return self.send_json({"log": jobs.log(key)})
                    if operation == "manifest.json":
                        return self.file(jobs.base(key) / operation, True)
                    if operation == "runtime.json":
                        return self.file(jobs.runtime_file(key), True)
                    output = folder(key)
                    if operation == "propagation.mp4":
                        return self.video(output / operation)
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
    settings = load_settings()
    handler = make_handler(settings)
    addresses = settings.get("listen_addresses", ["127.0.0.1"])
    with ExitStack() as stack:
        servers = [stack.enter_context(ThreadingHTTPServer((str(IPv4Address(address)), options.port), handler))
                   for address in addresses]
        for server in servers:
            print(f"NeuronSim Studio at http://{server.server_address[0]}:{server.server_port}", flush=True)
        for server in servers[1:]:
            Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
        servers[0].serve_forever()


if __name__ == "__main__":
    main()
