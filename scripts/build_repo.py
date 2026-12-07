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
import re
import shutil
import string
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
# Private sources are never named in logs unless --show-private is passed (local runs only).
SHOW_PRIVATE = False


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
        self.description = fields.get("description", "")
        self.homepage = fields.get("homepage", "")
        self.released = ""
        self.release_url = ""
        self.component = ""
        self.hidden = False
        self.asset_id = ""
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


def set_output(name, value):
    """Expose a value to later workflow steps (no-op outside GitHub Actions)."""
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a") as handle:
            handle.write(f"{name}={value}\n")


class AssetCache:
    """Remembers downloaded release assets between runs.

    An asset that was already seen (same id and size) is never downloaded again, so the
    download counters of the program repositories are not inflated by this repository's
    scheduled runs. Without a cache directory every asset is downloaded on every run.
    """

    def __init__(self, directory):
        self.directory = directory
        self.records = {}
        self.seen = set()
        self.downloaded = 0
        self.reused = 0
        self.before = None
        if directory:
            directory.mkdir(parents=True, exist_ok=True)
            try:
                self.records = json.loads((directory / "manifest.json").read_text())["assets"]
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                self.records = {}
            self.before = self.snapshot()

    def snapshot(self):
        files = sorted(path.name for path in self.directory.glob("*.deb"))
        return json.dumps({"assets": self.records, "files": files}, sort_keys=True)

    def record_for(self, asset):
        """What is known about this exact asset from an earlier run, if anything."""
        if not self.directory or asset.get("id") is None:
            return None
        self.seen.add(str(asset["id"]))
        record = self.records.get(str(asset["id"]))
        return record if record and record.get("size") == asset.get("size") else None

    def path_for(self, asset):
        return self.directory / f"{asset['id']}.deb"

    def remember(self, asset, deb=None):
        if self.directory and asset.get("id") is not None:
            self.records[str(asset["id"])] = {
                "size": asset.get("size"),
                "package": deb.package if deb else "",
                "version": deb.version if deb else "",
                "arch": deb.arch if deb else "",
                "sha256": deb.sha256 if deb else "",
            }

    def keep(self, asset, downloaded_path):
        """Move a freshly downloaded, accepted asset into the cache and return its new path."""
        if not self.directory or asset.get("id") is None:
            return downloaded_path
        shutil.move(str(downloaded_path), self.path_for(asset))
        return self.path_for(asset)

    def finish(self, debs):
        """Drop what is no longer needed, save the manifest and report whether the cache changed."""
        if not self.directory:
            return
        wanted = {d.asset_id for d in debs if d.asset_id}
        for file in self.directory.glob("*.deb"):
            if file.stem not in wanted:
                file.unlink()
        self.records = {key: value for key, value in self.records.items() if key in self.seen or key in wanted}
        after = self.snapshot()
        (self.directory / "manifest.json").write_text(json.dumps({"assets": self.records}, sort_keys=True))
        changed = after != self.before
        log(f"Downloads: {self.downloaded} new, {self.reused} reused from the cache")
        set_output("cache_changed", "true" if changed else "false")
        set_output("cache_key", "debs-" + hashlib.sha256(after.encode()).hexdigest()[:16])


def load_private_sources():
    """Sources from the APT_PRIVATE_SOURCES secret: kept out of the repository, the page and the logs."""
    raw = os.environ.get("APT_PRIVATE_SOURCES", "").strip()
    if not raw:
        return []
    try:
        entries = json.loads(raw)
        if not isinstance(entries, list):
            raise ValueError
        sources = []
        for entry in entries:
            component = entry.get("component", "extra")
            if not (isinstance(entry["repo"], str) and isinstance(entry["packages"], list)
                    and re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(component))):
                raise ValueError
            sources.append({**entry, "component": component, "hidden": True})
        return sources
    except (ValueError, KeyError, TypeError, AttributeError):
        raise BuildError("APT_PRIVATE_SOURCES is not valid (details are not printed to keep the log clean)") from None


def collect(config, token, workdir, cache):
    """Download the .deb assets of the newest releases of every source."""
    default_keep = int(config["keep_versions"])
    limits = {}
    found = {}

    for source in config["sources"]:
        limits.update({name: int(source.get("keep_versions", default_keep)) for name in source["packages"]})
        try:
            collect_source(source, config, token, workdir, found, cache)
        except BuildError:
            if source.get("hidden") and not SHOW_PRIVATE:
                raise BuildError("a private source failed (run locally with --show-private for details)") from None
            raise

    return prune(list(found.values()), limits, default_keep)


def collect_source(source, config, token, workdir, found, cache):
    hidden = bool(source.get("hidden"))
    quiet = hidden and not SHOW_PRIVATE
    component = source.get("component", config["component"])
    allowed_arches = set(config["architectures"]) | {"all"}
    allowed_packages = set(source["packages"])
    keep = int(source.get("keep_versions", config["keep_versions"]))
    repo = source["repo"]

    def say(message):
        if not quiet:
            log(message)

    def complain(message):
        warn("A private source skipped a file (run locally with --show-private for details)" if quiet else message)

    say(f"== {repo}")
    with_debs = 0
    for release in fetch_releases(repo, token):
        if release.get("draft"):
            continue
        if release.get("prerelease") and not source.get("prereleases", False):
            continue
        tag = release.get("tag_name", "?")
        assets = [a for a in release.get("assets", []) if a.get("name", "").endswith(".deb")]
        if not assets:
            say(f"   {tag}: no .deb assets, skipped")
            continue
        added = False
        for asset in assets:
            record = cache.record_for(asset)
            deb = None
            if record:
                if not record["package"] or record["package"] not in allowed_packages or record["arch"] not in allowed_arches:
                    say(f"   {tag}: {asset['name']} was skipped on an earlier run, not downloading it again")
                    continue
                if cache.path_for(asset).exists():
                    try:
                        deb = read_deb(cache.path_for(asset))
                    except ValueError:
                        deb = None
                    if deb is not None and deb.sha256 != record.get("sha256"):
                        deb = None
                    if deb is not None:
                        cache.reused += 1
            if deb is None:
                target = workdir / f"{len(found)}-{asset['name']}"
                download(asset["browser_download_url"], target)
                cache.downloaded += 1
                try:
                    deb = read_deb(target)
                except ValueError as exc:
                    cache.remember(asset)
                    complain(f"{repo} {tag} {asset['name']}: {exc}; skipped")
                    continue
                cache.remember(asset, deb)
                if deb.package not in allowed_packages:
                    complain(f"{repo} {tag} {asset['name']}: package '{deb.package}' is not in the allowlist {sorted(allowed_packages)}; skipped")
                    continue
                if deb.arch not in allowed_arches:
                    complain(f"{repo} {tag} {asset['name']}: architecture '{deb.arch}' is not enabled in config.json; skipped")
                    continue
                deb.path = cache.keep(asset, target)
            key = (deb.package, deb.version, deb.arch)
            if key in found:
                continue
            deb.released = str(release.get("published_at") or "")[:10]
            deb.release_url = str(release.get("html_url") or "")
            deb.component = component
            deb.hidden = hidden
            deb.asset_id = str(asset.get("id", "")) if cache.directory else ""
            found[key] = deb
            added = True
            say(f"   {tag}: {deb.package} {deb.version} {deb.arch}")
        if added:
            with_debs += 1
        if with_debs >= keep:
            break
    if with_debs == 0:
        say("   no usable .deb found yet")


def prune(debs, limits, default_keep):
    """Keep only the newest versions of every package and architecture (limit per package)."""
    groups = {}
    for deb in debs:
        groups.setdefault((deb.package, deb.arch), []).append(deb)
    result = []
    for group in groups.values():
        group.sort(key=functools.cmp_to_key(lambda x, y: compare_versions(y.version, x.version)))
        result.extend(group[:limits.get(group[0].package, default_keep)])
    return result


# ---------------------------------------------------------------- indexes

def content_hash(config, debs):
    """One opaque hash of everything the published site is built from.

    It covers the packages, the configuration (private sources included, but only as a hash) and
    this script, so a change to any of them is published and an unchanged repository is not.
    """
    entries = sorted(
        [d.component, d.package, d.version, d.arch, d.sha256, d.released, d.release_url, d.hidden]
        for d in debs
    )
    material = json.dumps(
        {
            "script": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "config": config,
            "packages": entries,
        },
        sort_keys=True,
    )
    return hashlib.sha256(material.encode()).hexdigest()


def published_hash(base_url):
    """The hash of the site that is live right now, or None when it cannot be determined."""
    try:
        request = urllib.request.Request(base_url.rstrip("/") + "/status.json", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response).get("hash")
    except (urllib.error.URLError, TimeoutError, ValueError, AttributeError):
        return None


def pool_name(deb):
    version = deb.version.split(":", 1)[-1]
    return f"pool/{deb.component}/{deb.package}/{deb.package}_{version}_{deb.arch}.deb"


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
    main_component = config["component"]
    # Every configured component is declared even while it is empty: a client that already asked for it
    # (for example "main extra") would otherwise get a warning on every apt update.
    wanted = {source.get("component", main_component) for source in config["sources"]} | {d.component for d in debs}
    components = [main_component] + sorted(wanted - {main_component})
    dist = out / "dists" / suite
    entries = []

    for component in components:
        for arch in config["architectures"]:
            directory = dist / component / f"binary-{arch}"
            directory.mkdir(parents=True)
            selected = sorted(
                (d for d in debs if d.component == component and d.arch in (arch, "all")),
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
        f"Components: {' '.join(components)}",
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

PAGE = string.Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="description" content="$description">
<title>$label</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%231f56c4'/%3E%3Ctext x='16' y='22' font-size='15' font-family='sans-serif' font-weight='700' text-anchor='middle' fill='white'%3EAG%3C/text%3E%3C/svg%3E">
<style>
:root {
  color-scheme: light dark;
  --bg: #f6f7f9;
  --surface: #ffffff;
  --text: #1b2330;
  --muted: #566275;
  --line: #d9dee6;
  --accent: #1f56c4;
  --accent-text: #ffffff;
  --code-bg: #eef1f5;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #161b24;
    --surface: #1d2430;
    --text: #e6eaf1;
    --muted: #9aa6b8;
    --line: #2c3646;
    --accent: #8db1ff;
    --accent-text: #0f1a33;
    --code-bg: #121720;
  }
}
* { box-sizing: border-box; }
html { background: var(--bg); }
body {
  margin: 0;
  padding: 3rem 1.25rem 4rem;
  font: 1rem/1.6 var(--sans);
  color: var(--text);
  background: var(--bg);
}
main { max-width: 44rem; margin: 0 auto; }
h1 { margin: 0 0 .4rem; font-size: 2.1rem; line-height: 1.15; letter-spacing: -.02em; }
h2 { margin: 2.6rem 0 .8rem; font-size: 1.3rem; line-height: 1.3; }
h3 { margin: 0; font-size: 1.1rem; line-height: 1.3; }
p { margin: 0 0 .9rem; }
.lead { color: var(--muted); font-size: 1.1rem; }
.muted { color: var(--muted); }
a { color: var(--accent); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

.code { position: relative; margin: 0 0 1rem; }
.code pre {
  margin: 0;
  padding: .95rem 5.2rem .95rem 1rem;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--code-bg);
  border: 1px solid var(--line);
  border-radius: 6px;
  font: .9rem/1.65 var(--mono);
}
.code button {
  position: absolute;
  top: .5rem;
  right: .5rem;
  padding: .3rem .75rem;
  font: .85rem/1.3 var(--sans);
  color: var(--accent-text);
  background: var(--accent);
  border: 0;
  border-radius: 5px;
  cursor: pointer;
}
.code button[hidden] { display: none; }

.pkg {
  margin: 0 0 1rem;
  padding: 1.1rem 1.2rem 1rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 10px;
}
.pkg-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .2rem 1rem; }
.pkg-version { color: var(--muted); font-size: .95rem; }
.pkg-desc { margin: .3rem 0 .7rem; }
.pkg-links { display: flex; flex-wrap: wrap; gap: .2rem 1.1rem; margin: 0 0 .8rem; }
.arches { display: flex; flex-wrap: wrap; gap: .35rem; margin: 0 0 .9rem; }
.arch {
  padding: .05rem .5rem;
  font: .8rem/1.5 var(--mono);
  color: var(--muted);
  border: 1px solid var(--line);
  border-radius: 4px;
}
.pkg .code { margin-bottom: .7rem; }
details { margin-top: .2rem; }
summary { cursor: pointer; color: var(--muted); font-size: .95rem; }
table { width: 100%; margin-top: .6rem; border-collapse: collapse; font-size: .95rem; }
th, td { padding: .4rem .5rem .4rem 0; text-align: left; border-top: 1px solid var(--line); }
th { color: var(--muted); font-weight: 500; }
td.ver { font-family: var(--mono); }
.more { margin: .8rem 0 0; color: var(--muted); font-size: .9rem; }
.empty { padding: 1rem 1.2rem; color: var(--muted); border: 1px dashed var(--line); border-radius: 10px; }
footer { margin-top: 3rem; color: var(--muted); font-size: .9rem; }
footer code { font-family: var(--mono); word-break: break-word; }
@media (max-width: 30rem) {
  body { padding-top: 2rem; }
  h1 { font-size: 1.7rem; }
}
</style>
</head>
<body>
<main>
<h1>$label</h1>
<p class="lead">Add the repository once, then install programs and receive their updates with apt.</p>

<h2>Add the repository</h2>
<p>Works on Debian 12+, Ubuntu 22.04+ and Linux Mint 21+. Run these commands in a terminal:</p>
<div class="code">
<pre id="setup">sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL $base/key.asc -o /etc/apt/keyrings/agteamdev.asc
sudo curl -fsSL $base/agteamdev.sources -o /etc/apt/sources.list.d/agteamdev.sources
sudo apt update</pre>
<button type="button" data-copy="setup" hidden>Copy</button>
</div>

<h2>Programs</h2>
<p class="muted">The latest version of each program. This repository checks for new releases automatically.</p>
$packages

<footer>
<p>Updated <time id="updated" datetime="$updated_iso">$updated</time><span id="updated-ago"></span>.</p>
<details>
<summary>Verify the signing key</summary>
<p>The repository is signed with the key below. After adding it, you can compare the fingerprint:</p>
<div class="code">
<pre id="verify">gpg --show-keys --fingerprint /etc/apt/keyrings/agteamdev.asc</pre>
<button type="button" data-copy="verify" hidden>Copy</button>
</div>
<p><code>$fingerprint</code></p>
</details>
</footer>
</main>
<script>
(function () {
  var stamp = document.getElementById("updated");
  var target = document.getElementById("updated-ago");
  if (!stamp || !target || !window.Intl || !Intl.RelativeTimeFormat) return;
  var then = Date.parse(stamp.getAttribute("datetime"));
  var rtf = new Intl.RelativeTimeFormat("en", { numeric: "always" });
  function show() {
    var minutes = Math.floor((Date.now() - then) / 60000);
    var text;
    if (minutes < 1) text = "just now";
    else if (minutes < 60) text = rtf.format(-minutes, "minute");
    else if (minutes < 2880) text = rtf.format(-Math.floor(minutes / 60), "hour");
    else text = rtf.format(-Math.floor(minutes / 1440), "day");
    target.textContent = " (" + text + ")";
  }
  show();
  setInterval(show, 60000);
})();
document.querySelectorAll("button[data-copy]").forEach(function (button) {
  button.hidden = false;
  button.setAttribute("aria-live", "polite");
  button.addEventListener("click", function () {
    var source = document.getElementById(button.dataset.copy);
    var text = source.textContent.trim();
    function done(label) {
      button.textContent = label;
      setTimeout(function () { button.textContent = "Copy"; }, 1800);
    }
    function fallback() {
      var range = document.createRange();
      range.selectNodeContents(source);
      var selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      done("Press Ctrl+C");
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done("Copied"); }, fallback);
    } else {
      fallback();
    }
  });
});
</script>
</body>
</html>
""")


def arch_order(arch):
    return (arch == "all", arch)


def group_packages(debs, repos):
    """Group files by package: newest version first, architectures per version."""
    groups = {}
    for deb in debs:
        groups.setdefault(deb.package, []).append(deb)
    result = []
    for name in sorted(groups):
        members = groups[name]
        versions = sorted(
            {d.version for d in members},
            key=functools.cmp_to_key(lambda a, b: compare_versions(b, a)),
        )
        newest = next(d for d in members if d.version == versions[0])
        result.append({
            "name": name,
            "description": newest.description,
            "homepage": newest.homepage,
            "repo": repos.get(name, ""),
            "released": newest.released,
            "notes": newest.release_url,
            "versions": [
                (v, sorted({d.arch for d in members if d.version == v}, key=arch_order))
                for v in versions
            ],
        })
    return result


def render_package(package, index):
    esc = html.escape
    name = esc(package["name"])
    latest, latest_arches = package["versions"][0]
    command_id = f"install-{index}"
    released = f" (released {esc(package['released'])})" if package["released"] else ""
    parts = [
        '<section class="pkg">',
        f'<div class="pkg-head"><h3>{name}</h3><span class="pkg-version">Latest version {esc(latest)}{released}</span></div>',
    ]
    if package["description"]:
        parts.append(f'<p class="pkg-desc">{esc(package["description"])}</p>')
    links = []
    if package["notes"].startswith("https://github.com/"):
        links.append(f'<a href="{esc(package["notes"], quote=True)}" rel="noopener">Release notes</a>')
    homepage = package["homepage"]
    if homepage.startswith(("https://", "http://")):
        links.append(f'<a href="{esc(homepage, quote=True)}" rel="noopener">Project page</a>')
    if links:
        parts.append('<p class="pkg-links">' + "".join(links) + "</p>")
    parts.append('<div class="arches">' + "".join(f'<span class="arch">{esc(a)}</span>' for a in latest_arches) + "</div>")
    parts.append(
        f'<div class="code"><pre id="{command_id}">sudo apt install {name}</pre>'
        f'<button type="button" data-copy="{command_id}" hidden>Copy</button></div>'
    )
    older = package["versions"][1:]
    if older:
        rows = "".join(
            f'<tr><td class="ver">{esc(v)}</td><td>{esc(", ".join(arches))}</td></tr>'
            for v, arches in older
        )
        parts.append(
            f"<details><summary>Older versions ({len(older)})</summary>"
            f"<table><tr><th>Version</th><th>Architectures</th></tr>{rows}</table></details>"
        )
    if package["repo"]:
        url = html.escape(f"https://github.com/{package['repo']}/releases", quote=True)
        lead = "Even older versions are" if older else "Older versions are"
        parts.append(f'<p class="more">{lead} listed in <a href="{url}" rel="noopener">all releases on GitHub</a>.</p>')
    parts.append("</section>")
    return "\n".join(parts)


def write_site_files(config, debs, out, fingerprint):
    base = config["base_url"].rstrip("/")
    sources = (
        "Types: deb\n"
        f"URIs: {base}/\n"
        f"Suites: {config['suite']}\n"
        f"Components: {config['component']}\n"
        "Signed-By: /etc/apt/keyrings/agteamdev.asc\n"
    )
    (out / "agteamdev.sources").write_text(sources)

    repos = {name: source["repo"] for source in config["sources"] for name in source["packages"]}
    packages = group_packages([d for d in debs if not d.hidden], repos)
    built = datetime.now(timezone.utc)
    if packages:
        body = "\n".join(render_package(p, i) for i, p in enumerate(packages, 1))
    else:
        body = '<p class="empty">No programs have been published yet.</p>'

    page = PAGE.substitute(
        label=html.escape(config["label"]),
        description=html.escape(config["description"]),
        base=html.escape(base),
        packages=body,
        updated=built.strftime("%Y-%m-%d %H:%M UTC"),
        updated_iso=built.strftime("%Y-%m-%dT%H:%M:%SZ"),
        fingerprint=" ".join(fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4)),
    )
    (out / "index.html").write_text(page)


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--out", default="_site")
    parser.add_argument("--cache", help="directory that keeps downloaded packages between runs")
    parser.add_argument("--force", action="store_true", help="publish even if nothing changed")
    parser.add_argument("--published-url", help="where the live site is (default: base_url of the configuration)")
    parser.add_argument("--show-private", action="store_true", help="print details of private sources (local runs only)")
    args = parser.parse_args()
    global SHOW_PRIVATE
    SHOW_PRIVATE = args.show_private

    config = json.loads(Path(args.config).read_text())
    for key in ("origin", "label", "description", "base_url", "suite", "component",
                "architectures", "keep_versions", "sources"):
        if key not in config:
            raise BuildError(f"config.json lacks '{key}'")
    config["sources"] = config["sources"] + load_private_sources()

    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    token = os.environ.get("GITHUB_TOKEN") or None
    cache = AssetCache(Path(args.cache) if args.cache else None)
    with tempfile.TemporaryDirectory(prefix="debs-") as tmp:
        debs = collect(config, token, Path(tmp), cache)
        cache.finish(debs)
        current = content_hash(config, debs)
        force = args.force or os.environ.get("FORCE_PUBLISH") == "true"
        if not force and current == published_hash(args.published_url or config["base_url"]):
            log("Nothing changed since the last publication; the site is left as it is")
            set_output("publish", "false")
            return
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
    (out / "status.json").write_text(json.dumps({
        "hash": current,
        "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }) + "\n")
    set_output("publish", "true")
    log(f"Done: {len(debs)} package file(s), {total // 1024} KiB, key {fingerprint}")


if __name__ == "__main__":
    try:
        main()
    except BuildError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        sys.exit(1)
