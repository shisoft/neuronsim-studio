"""Stage data-only snapshots of model packages. Never import code on the web head."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys
import tempfile
import zipfile

LIMIT = 32 * 1024 * 1024


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(files):
    return digest(json.dumps(files, sort_keys=True, separators=(",", ":")).encode())


def unpack(archive, target):
    with zipfile.ZipFile(archive) as z:
        members = z.infolist()
        if len(members) > 4096 or sum(m.file_size for m in members) > LIMIT:
            raise ValueError("Package exceeds the unpacked file or size limit")
        for m in members:
            parts = m.filename.rstrip("/").split("/")
            if any(p in ("", ".", "..", ".git") for p in parts) or "\\" in m.filename:
                raise ValueError("Invalid archive path")
            if stat.S_IFMT(m.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG):
                raise ValueError("Package entries must be regular files or directories")
            dest = target.joinpath(*parts)
            if m.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as f:
                    f.write(z.read(m))


def git_archive(request, work, archive):
    url, ref = request["url"], request.get("ref") or "HEAD"
    if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", url) or ".." in url:
        raise ValueError("Use a public HTTPS GitHub repository URL")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", ref) or ".." in ref:
        raise ValueError("Invalid Git reference")
    repo = work / "repo"
    env = {"PATH": os.defpath, "HOME": str(work), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https"}
    def git(*args):
        return subprocess.check_output(["git", "-c", "http.followRedirects=false", *args],
                                       env=env, timeout=90, cwd=work)
    git("init", "--bare", "-q", str(repo))
    git("-C", str(repo), "fetch", "-q", "--depth=1", "--no-tags", url, ref)
    commit = git("-C", str(repo), "rev-parse", "FETCH_HEAD^{commit}").decode().strip()
    git("-C", str(repo), "archive", "--format=zip", "-o", str(archive), commit)
    return commit


def resolve(store, request):
    store.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        work = Path(tmp)
        archive = work / "source.zip"
        if request["kind"] == "git":
            revision = git_archive(request, work, archive)
        elif request["kind"] == "zip":
            contents = base64.b64decode(request["archive"], validate=True)
            if len(contents) > 8 * 1024 * 1024:
                raise ValueError("ZIP uploads must be 8 MiB or smaller")
            archive.write_bytes(contents)
            revision = digest(archive.read_bytes())
        else:
            raise ValueError("Select ZIP or Git")
        if archive.stat().st_size > LIMIT:
            raise ValueError("Archive is too large")
        tree = work / "tree"
        tree.mkdir()
        unpack(archive, tree)
        spec = json.loads((tree / "studio-runtime.json").read_text())
        files = {p.relative_to(tree).as_posix(): digest(p.read_bytes())
                 for p in sorted(tree.rglob("*")) if p.is_file()}
        entry = spec["entrypoint"]
        if entry not in files or not entry.endswith(".py"):
            raise ValueError("entrypoint must name a packaged Python file")
        mods = [p for p in files if p.lower().endswith(".mod")]
        if any(Path(p).parent != Path("mechanisms") for p in mods):
            raise ValueError("Place .mod files directly under mechanisms/")
        inputs = {p: h for p,h in files.items() if p.startswith("mechanisms/")}
        name = spec.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError("Provide a runtime name of 1 to 100 characters")
        dest = store / fingerprint(files)
        try:
            tree.rename(dest)
        except OSError:
            if not dest.is_dir(): raise
        return dict(name=name.strip(), revision=revision, root=str(dest), entrypoint=str(dest / entry),
                    sources=[p for p in files if p != entry], files=files,
                    mechanism_files=inputs, mechanism_digest=fingerprint(inputs) if mods else None)


if __name__ == "__main__":
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (2 * LIMIT, 2 * LIMIT))
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        print(json.dumps(resolve(Path(sys.argv[1]).resolve(), json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc))
