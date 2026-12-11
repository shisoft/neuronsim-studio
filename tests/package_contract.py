"""Exercise package pinning, Git updates and lazy native mechanism builds."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio import package_worker, runtime_package

SPEC = '{"name":"Test adapter","entrypoint":"src/model.py"}'
MOD = "NEURON { SUFFIX studioprobe RANGE value }\nPARAMETER { value = 1 }\n"


def archive(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return {"kind":"zip", "archive":base64.b64encode(buf.getvalue()).decode()}


class PackageContract(unittest.TestCase):
    def test_git_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repository"
            repo.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            git("init", "-q", "-b", "main")
            (repo / "studio-runtime.json").write_text(SPEC)
            (repo / "src").mkdir()
            entry = repo / "src/model.py"
            entry.write_text("def simulate(run): pass\n")
            (repo / "mechanisms").mkdir()
            mod = repo / "mechanisms/test.mod"
            mod.write_text(MOD)
            include = repo / "mechanisms/constants.inc"
            include.write_text("1")
            url = "https://github.com/example/model"
            real = subprocess.check_output
            def fetch_local(cmd, **kw):
                if url in cmd:
                    cmd = [str(repo) if arg == url else arg for arg in cmd]
                    kw["env"] = dict(kw["env"], GIT_ALLOW_PROTOCOL="file")
                return real(cmd, **kw)
            def snapshot():
                git("add", "-A")
                git("-c","user.name=Fixture","-c","user.email=test@localhost","commit","-qm","test")
                with patch.object(subprocess, "check_output", fetch_local):
                    return runtime_package.resolve(root/"store", {"kind":"git","url":url,"ref":"main"})
            first = snapshot()
            entry.write_text("def simulate(run): return 1\n")
            second = snapshot()
            self.assertNotEqual(first["revision"], second["revision"])
            self.assertEqual(first["mechanism_digest"], second["mechanism_digest"])
            self.assertEqual(Path(first["entrypoint"]).read_text(), "def simulate(run): pass\n")
            include.write_text("2")
            third = snapshot()
            self.assertNotEqual(second["mechanism_digest"], third["mechanism_digest"])
            mod.unlink()
            self.assertIsNone(snapshot()["mechanism_digest"])

    @unittest.skipUnless(os.environ.get("STUDIO_TEST_RUNTIME_IMAGE"), "requires a preloaded rootless Podman image")
    def test_isolated_replay(self):
        from server_contract import fixture, CELLS
        from studio.engine import run
        import numpy as np
        from hashlib import sha256
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, engine = fixture(root)
            code = """from neuron import h
def simulate(run):
    cell = h.Section()
    cell.insert('studioprobe')
    h.finitialize(-65)
    ids = run.experiment['simulate']
    run.save_population(ids, [0.], [[cell(0.5).v] for _ in ids], [], [])
    run.save_summary(solver='NEURON')
"""
            package = runtime_package.resolve(root/"packages",archive({
                "studio-runtime.json":SPEC,"src/model.py":code,"mechanisms/test.mod":MOD}))
            package.update(image=os.environ["STUDIO_TEST_RUNTIME_IMAGE"],cache=str(root/"cache"))
            manifest = dict(package=package, model_entrypoint=package["entrypoint"],
                model_runtime="test", model_overrides={}, data=str(data),engine=str(engine),
                dataset_kind="minnie",input_sha256={"column/edges.csv":sha256((data/"column/edges.csv").read_bytes()).hexdigest()},
                experiment=dict(model="test",dataset="minnie",simulate=CELLS,stimulate=CELLS[:1],branches=[]))
            run(manifest, root/"job",1)
            with np.load(root/"job/long_protocol/recordings.npz") as recordings:
                np.testing.assert_array_equal(recordings["soma_mv"],[[-65.],[-65.]])

    def test_zip_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                runtime_package.resolve(Path(tmp),archive({"../outside":"content"}))

    def test_native_cache(self):
        tool = Path(sys.executable).with_name("nrnivmodl")
        if not tool.exists():
            self.skipTest("Run with the NEURON worker Python to exercise nrnivmodl")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"studio-runtime.json":SPEC,"src/model.py":"def simulate(run): pass",
                     "mechanisms/probe.mod":MOD}
            package = runtime_package.resolve(root/"packages",archive(files))
            builds = []
            def compile_fixture(image, mounts, work, cmd, threads):
                # Run the actual compiler on this trusted fixture, without a container engine.
                builds.append(image)
                subprocess.run([str(tool), str(mounts[0][0])], cwd=mounts[1][0], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env=dict(os.environ,PATH=str(tool.parent)+":"+os.environ["PATH"]))
            with patch.object(package_worker, "container", compile_fixture):
                def build(p):
                    return package_worker.library(p,"test-image",root/"cache",1)
                with ThreadPoolExecutor(2) as pool:
                    a,b = pool.map(build,[package,package])
                self.assertEqual(a,b)
                self.assertEqual(len(builds),1)
                subprocess.run([sys.executable,"-c","from neuron import h; import sys; h.nrn_load_dll(sys.argv[1]); s=h.Section(); s.insert('studioprobe')", str(a)], check=True, env=dict(os.environ, NEURON_MODULE_OPTIONS="-nogui"))
                files["mechanisms/probe.mod"] = MOD.replace("= 1","= 2")
                self.assertNotEqual(build(runtime_package.resolve(root/"packages",archive(files))),a)
                self.assertEqual(len(builds),2)


if __name__ == "__main__":
    unittest.main()
