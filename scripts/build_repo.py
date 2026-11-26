#!/usr/bin/env python3
"""Build a signed APT repository from the .deb assets of GitHub Releases.

The repository is rebuilt from scratch on every run: nothing but the
configuration is stored in git, GitHub Releases stay the single source of truth.
Any error aborts the run so a half-built repository is never published.
"""

import argparse
import functools
import gzip
import hashlib
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
USER_AGENT = "agteam-apt-builder"
MAX_DEB_BYTES = 200 * 1024 * 1024
# GitHub Pages sites may not exceed 1 GB; stay below it with a margin.
MAX_SITE_BYTES = 900 * 1024 * 1024
CHECKSUM_FIELDS = {"filename", "size", "md5sum", "sha1", "sha256", "sha512"}


class BuildError(Exception):
    pass


def log(message):
    print(message, flush=True)


def warn(message):
    print(f"::warning::{message}", flush=True)


# ---------------------------------------------------------------- network

def http_open(url, token=None, accept="application/vnd.github+json"):
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last_error = None
    for attempt in range(3):
        try:
            return urllib.request.urlopen(
                urllib.request.Request(url, headers=headers), timeout=60
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 422):
                raise BuildError(f"HTTP {exc.code} for {url}") from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
        time.sleep(2 * (attempt + 1))
    raise BuildError(f"cannot fetch {url}: {last_error}")


def fetch_releases(repo, token):
    # The "latest release" endpoint ignores pre-releases, so list all releases.
    url = f"{API}/repos/{repo}/releases?per_page=30"
    with http_open(url, token) as response:
        return json.load(response)


def download(url, dest):
    # Release assets of public repositories need no token; sending one to the
    # storage host the download redirects to would be rejected.
    with http_open(url, accept="application/octet-stream") as response, open(dest, "wb") as out:
        total = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DEB_BYTES:
                raise BuildError(f"{url} is larger than {MAX_DEB_BYTES // 1024 // 1024} MB")
            out.write(chunk)


# ---------------------------------------------------------------- packages

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Deb:
    def __init__(self, path, control):
        self.path = path
        self.control = control
        fields = {}
        for line in control.splitlines():
            if line and not line[0].isspace() and ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip().lower()] = value.strip()
        self.package = fields.get("package", "")
        self.version = fields.get("version", "")
        self.arch = fields.get("architecture", "")
        self.size = path.stat().st_size
        self.sha256 = sha256_file(path)
        self.rel_path = ""


def read_deb(path):
    result = subprocess.run(
        ["dpkg-deb", "--field", str(path)], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or "not a valid .deb file")
    deb = Deb(path, result.stdout)
    if not (deb.package and deb.version and deb.arch):
        raise ValueError("control data lacks Package, Version or Architecture")
    return deb


def compare_versions(a, b):
    for operator, value in (("lt", -1), ("gt", 1)):
        check = subprocess.run(["dpkg", "--compare-versions", a, operator, b])
        if check.returncode == 0:
            return value
    return 0


def collect(config, token, workdir):
    """Download the .deb assets of the newest releases of every source."""
    keep = int(config["keep_versions"])
    allowed_arches = set(config["architectures"]) | {"all"}
    found = {}

    for source in config["sources"]:
        repo = source["repo"]
        allowed_packages = set(source["packages"])
        with_debs = 0
        log(f"== {repo}")
        for release in fetch_releases(repo, token):
            if release.get("draft"):
                continue
            if release.get("prerelease") and not source.get("prereleases", False):
                continue
            tag = release.get("tag_name", "?")
            assets = [a for a in release.get("assets", []) if a.get("name", "").endswith(".deb")]
            if not assets:
                log(f"   {tag}: no .deb assets, skipped")
                continue
            added = False
            for asset in assets:
                target = workdir / f"{len(found)}-{asset['name']}"
                download(asset["browser_download_url"], target)
                try:
                    deb = read_deb(target)
                except ValueError as exc:
                    warn(f"{repo} {tag} {asset['name']}: {exc}; skipped")
                    continue
                if deb.package not in allowed_packages:
                    warn(f"{repo} {tag} {asset['name']}: package '{deb.package}' is not in the allowlist {sorted(allowed_packages)}; skipped")
                    continue
                if deb.arch not in allowed_arches:
                    warn(f"{repo} {tag} {asset['name']}: architecture '{deb.arch}' is not enabled in config.json; skipped")
                    continue
                key = (deb.package, deb.version, deb.arch)
                if key in found:
                    continue
                found[key] = deb
                added = True
                log(f"   {tag}: {deb.package} {deb.version} {deb.arch}")
            if added:
                with_debs += 1
            if with_debs >= keep:
                break
        if with_debs == 0:
            log("   no usable .deb found yet")

    return prune(list(found.values()), keep)


def prune(debs, keep):
    """Keep only the newest `keep` versions of every package and architecture."""
    groups = {}
    for deb in debs:
        groups.setdefault((deb.package, deb.arch), []).append(deb)
    result = []
    for group in groups.values():
        group.sort(key=functools.cmp_to_key(lambda x, y: compare_versions(y.version, x.version)))
        result.extend(group[:keep])
    return result


# ---------------------------------------------------------------- indexes

def pool_name(deb):
    version = deb.version.split(":", 1)[-1]
    return f"pool/main/{deb.package[0]}/{deb.package}/{deb.package}_{version}_{deb.arch}.deb"


def packages_stanza(deb):
    lines = []
    skipping = False
    for line in deb.control.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            skipping = line.split(":", 1)[0].strip().lower() in CHECKSUM_FIELDS
        if not skipping:
            lines.append(line.rstrip())
    lines += [f"Filename: {deb.rel_path}", f"Size: {deb.size}", f"SHA256: {deb.sha256}"]
    return "\n".join(lines) + "\n"


def write_gz(path, data):
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(data)


def build_indexes(config, debs, out):
    suite = config["suite"]
    component = config["component"]
    dist = out / "dists" / suite
    entries = []

    for arch in config["architectures"]:
        directory = dist / component / f"binary-{arch}"
        directory.mkdir(parents=True)
        selected = sorted(
            (d for d in debs if d.arch in (arch, "all")),
            key=lambda d: (d.package, d.rel_path),
        )
        text = "\n".join(packages_stanza(d) for d in selected).encode()
        (directory / "Packages").write_bytes(text)
        write_gz(directory / "Packages.gz", text)
        for name in ("Packages", "Packages.gz"):
            file = directory / name
            entries.append((sha256_file(file), file.stat().st_size, f"{component}/binary-{arch}/{name}"))

    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S UTC")
    release = [
        f"Origin: {config['origin']}",
        f"Label: {config['label']}",
        f"Suite: {suite}",
        f"Codename: {suite}",
        f"Date: {now}",
        f"Architectures: {' '.join(config['architectures'])}",
        f"Components: {component}",
        f"Description: {config['description']}",
        "SHA256:",
    ]
    release += [f" {digest} {size} {path}" for digest, size, path in entries]
    (dist / "Release").write_text("\n".join(release) + "\n")
    return dist


# ---------------------------------------------------------------- signing

def run_gpg(home, args, passphrase=None, stdout=False):
    command = ["gpg", "--homedir", str(home), "--batch", "--yes", "--pinentry-mode", "loopback"]
    if passphrase:
        command += ["--passphrase-fd", "0"]
    result = subprocess.run(
        command + args,
        input=passphrase.encode() if passphrase else None,
        capture_output=True,
    )
    if result.returncode != 0:
        raise BuildError("gpg failed: " + result.stderr.decode(errors="replace").strip())
    return result.stdout.decode() if stdout else None


def sign(dist, out):
    private_key = os.environ.get("APT_GPG_PRIVATE_KEY", "").strip()
    passphrase = os.environ.get("APT_GPG_PASSPHRASE") or None
    if not private_key:
        raise BuildError("secret APT_GPG_PRIVATE_KEY is not set")

    home = Path(tempfile.mkdtemp(prefix="gnupg-"))
    home.chmod(0o700)
    try:
        key_file = home / "private.asc"
        key_file.write_text(private_key + "\n")
        run_gpg(home, ["--import", str(key_file)])
        key_file.unlink()

        listing = run_gpg(home, ["--with-colons", "--list-secret-keys"], stdout=True)
        fingerprint = next(
            (line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")), None
        )
        if not fingerprint:
            raise BuildError("no secret key found after import")

        release = dist / "Release"
        run_gpg(home, ["--local-user", fingerprint, "--clearsign", "-o", str(dist / "InRelease"), str(release)], passphrase)
        run_gpg(home, ["--local-user", fingerprint, "--armor", "--detach-sign", "-o", str(dist / "Release.gpg"), str(release)], passphrase)
        (out / "key.asc").write_text(run_gpg(home, ["--armor", "--export", fingerprint], stdout=True))
        return fingerprint
    finally:
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True)
        shutil.rmtree(home, ignore_errors=True)


# ---------------------------------------------------------------- site files

def write_site_files(config, debs, out, fingerprint):
    base = config["base_url"].rstrip("/")
    suite, component = config["suite"], config["component"]
    sources = (
        "Types: deb\n"
        f"URIs: {base}/\n"
        f"Suites: {suite}\n"
        f"Components: {component}\n"
        "Signed-By: /etc/apt/keyrings/agteam.asc\n"
    )
    (out / "agteam.sources").write_text(sources)

    spaced = " ".join(fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4))
    rows = "\n".join(
        f"<tr><td>{html.escape(d.package)}</td><td>{html.escape(d.version)}</td><td>{html.escape(d.arch)}</td></tr>"
        for d in sorted(debs, key=lambda d: (d.package, d.arch, d.version))
    ) or '<tr><td colspan="3">No packages published yet.</td></tr>'
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(config['label'])}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 2rem auto; padding: 0 1rem; }}
pre {{ background: rgba(127,127,127,.15); padding: .8rem; overflow-x: auto; }}
td, th {{ padding: .2rem .8rem .2rem 0; text-align: left; }}
</style>
</head>
<body>
<h1>{html.escape(config['label'])}</h1>
<p>Add the repository (Debian 12+, Ubuntu 22.04+):</p>
<pre>sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL {base}/key.asc -o /etc/apt/keyrings/agteam.asc
sudo curl -fsSL {base}/agteam.sources -o /etc/apt/sources.list.d/agteam.sources
sudo apt update</pre>
<p>Then install a package with <code>sudo apt install &lt;package&gt;</code>. Updates arrive with <code>sudo apt upgrade</code>.</p>
<p>Signing key fingerprint: <code>{spaced}</code></p>
<h2>Packages</h2>
<table><tr><th>Package</th><th>Version</th><th>Architecture</th></tr>
{rows}
</table>
</body>
</html>
"""
    (out / "index.html").write_text(page)


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--out", default="_site")
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text())
    for key in ("origin", "label", "description", "base_url", "suite", "component",
                "architectures", "keep_versions", "sources"):
        if key not in config:
            raise BuildError(f"config.json lacks '{key}'")

    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    token = os.environ.get("GITHUB_TOKEN") or None
    with tempfile.TemporaryDirectory(prefix="debs-") as tmp:
        debs = collect(config, token, Path(tmp))
        for deb in debs:
            deb.rel_path = pool_name(deb)
            target = out / deb.rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(deb.path, target)

    total = sum(d.size for d in debs)
    if total > MAX_SITE_BYTES:
        raise BuildError(f"packages total {total // 1024 // 1024} MB, over the Pages limit margin; lower keep_versions")

    dist = build_indexes(config, debs, out)
    fingerprint = sign(dist, out)
    write_site_files(config, debs, out, fingerprint)
    log(f"Done: {len(debs)} package file(s), {total // 1024} KiB, key {fingerprint}")


if __name__ == "__main__":
    try:
        main()
    except BuildError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        sys.exit(1)
