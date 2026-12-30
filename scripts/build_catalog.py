#!/usr/bin/env python3
"""Check the packs in packs/ and build the catalog raptaboard downloads.

    python3 scripts/build_catalog.py --check
    python3 scripts/build_catalog.py --tag v1 --out dist

`--check` only checks the packs (CI on every pull request). With `--tag`, it
also writes into `--out` every pack file as a release asset named
`<pack id>.<file>` and `catalog.json`, which lists each pack with its files'
download URLs (the release of that tag), sizes and SHA-256 checksums. The
release workflow then signs `catalog.json` (`catalog.json.sig`) and
publishes the lot as a GitHub release.

A pack's files may also come from another repository's GitHub release
([[source]]: `repo`, `tag` and the `files` it takes): each is downloaded
(kept in `--cache`), checked against that release's `SHA256SUMS`, checked
like a file of the pack's own, and listed with its URL there. A tag with a
`-` (`v3-pre.1`) builds a pre-release catalog, which may use pre-release
sources (`v0.1.0-pre.2`); a release catalog (`v3`) may not.

A file may also stay on its maker's own server ([[download]]: `path`, `url`,
`size`, `sha256`, and if they apply `only`, the computers it's for, and
`unpack`, how it's compressed): it's downloaded here to check it, never
published, and listed with that URL. That's for files that may only be
downloaded from their maker, such as Cisco's video decoder.

A pack holds sections, mixed as needed: [[sound]] (name and file; a
built-in sound's name replaces it in raptaboard), [[image]], [[field]],
[[plugin]], [[layout]] (file, optional name) and [[decoder]] (a video decoder's
library for one kind of computer; its name, "h264", may repeat). `kind` is an optional label.

A [[plugin]]'s file is its WebAssembly component (`alerts.wasm`); its
manifest, raptaboard's plugin.toml, sits beside it named for it
(`alerts.toml`). The catalog gives each plugin its manifest's name and the
permissions it asks for, which raptaboard shows before installing and holds
the plugin to.

A [[field]]'s file is a WPILib field JSON; the image it names goes in the
pack beside it, and is listed with it.

The catalog format (`format` 1) is read by raptaboard
(crates/app/src/content.rs there); change both together.
"""

from __future__ import annotations

import argparse
import bz2
import hashlib
import json
import re
import shutil
import sys
import tomllib
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORMAT = 1
REPO = "tuffinmuffin/raptaboard-content"
REQUIRED = ["id", "name", "version", "min_app", "summary", "license", "credits"]
# Each section a pack may have, the catalog key it becomes, and the file
# types it takes. A sound has a name; the others may (else the file's).
SECTIONS = {
    "sound": ("sounds", {".mp3", ".wav", ".ogg", ".flac"}),
    "image": ("images", {".png", ".jpg", ".jpeg", ".svg"}),
    "field": ("fields", {".json"}),
    "plugin": ("plugins", {".wasm"}),
    "layout": ("layouts", {".json"}),
    "decoder": ("decoders", {".dll", ".dylib", ".so"}),
}
ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
# What a plugin's manifest may ask for (raptaboard's plugin.toml [permissions]).
PERMISSIONS = ["publish", "sound", "background", "storage"]
# Another repository's release a pack takes files from.
SOURCE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SOURCE_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A file on its maker's own server ([[download]]), and the computers one is for.
HTTPS_URL = re.compile(r"^https://[A-Za-z0-9.-]+/[^\s]+$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SYSTEMS = {"os": ["windows", "macos", "linux"], "arch": ["x86_64", "aarch64"]}
# Where downloaded source files are kept between runs.
CACHE = ROOT / ".cache"
# The largest file downloaded (raptaboard's own limit for a pack file).
DOWNLOAD_LIMIT = 200 << 20

# Reads a URL's bytes: the network in the scripts, a stand-in in tests.
Fetch = Callable[[str], bytes]


class PackError(Exception):
    """A pack that's wrong, with what's wrong."""


def http_get(url: str) -> bytes:
    """`url`'s bytes, at most DOWNLOAD_LIMIT."""
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read(DOWNLOAD_LIMIT + 1)
    if len(data) > DOWNLOAD_LIMIT:
        raise PackError(f"{url}: over {DOWNLOAD_LIMIT >> 20} MB")
    return data


def is_prerelease(tag: str) -> bool:
    """Whether `tag` names a pre-release: it has a `-` (`v0.1.0-pre.2`)."""
    return "-" in tag


def release_url(repo: str, tag: str, name: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/{name}"


def sums(text: str) -> dict[str, str]:
    """A `SHA256SUMS` file (`sha256sum`'s output): each file's checksum."""
    out = {}
    for line in text.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            out[parts[1].lstrip("*").strip()] = parts[0].lower()
    return out


def fetch_source(source: dict, where: str, fetch: Fetch, cache: Path) -> dict[str, tuple[Path, str]]:
    """A [[source]]'s files, downloaded (or found in `cache`) and checked
    against its release's SHA256SUMS: each file's name, where it is now and
    its URL."""
    repo, tag, files = source.get("repo"), source.get("tag"), source.get("files")
    if not isinstance(repo, str) or not SOURCE_REPO.match(repo):
        raise PackError(f"{where}: a [[source]]'s repo is owner/name")
    if not isinstance(tag, str) or not SOURCE_TAG.match(tag):
        raise PackError(f"{where}: a [[source]]'s tag is a release tag, like v1.0.0")
    if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
        raise PackError(f"{where}: a [[source]] lists the files it takes, as text")
    try:
        listed = sums(fetch(release_url(repo, tag, "SHA256SUMS")).decode("utf-8"))
    except PackError:
        raise
    except Exception as e:
        raise PackError(f"{where}: {repo} {tag}: no SHA256SUMS ({e})") from e
    out = {}
    for name in files:
        if not FILE.match(name):
            raise PackError(f"{where}: {name!r}: file names are letters, digits, . _ -")
        want = listed.get(name)
        if want is None:
            raise PackError(f"{where}: {repo} {tag} has no {name} in its SHA256SUMS")
        path = cache / repo.replace("/", "_") / tag / name
        if not (path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == want):
            try:
                data = fetch(release_url(repo, tag, name))
            except PackError:
                raise
            except Exception as e:
                raise PackError(f"{where}: {repo} {tag}: couldn't download {name} ({e})") from e
            if hashlib.sha256(data).hexdigest() != want:
                raise PackError(f"{where}: {repo} {tag}: {name} doesn't match its SHA256SUMS")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        out[name] = (path, release_url(repo, tag, name))
    return out


def is_size(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def fetch_download(item: dict, where: str, fetch: Fetch, cache: Path) -> tuple[str, dict]:
    """A [[download]]'s name and catalog entry, once its file (downloaded, or
    found in `cache`) and what it unpacks to match their sizes and checksums."""
    if unknown := sorted(set(item) - {"path", "url", "size", "sha256", "only", "unpack"}):
        raise PackError(f"{where}: a [[download]] has no {unknown}")
    path, url, size, sha = (item.get(k) for k in ("path", "url", "size", "sha256"))
    if not isinstance(path, str) or not FILE.match(path):
        raise PackError(f"{where}: a [[download]]'s path is a file name: letters, digits, . _ -")
    if not isinstance(url, str) or not HTTPS_URL.match(url):
        raise PackError(f"{where}: {path}: a [[download]]'s url is an https:// address")
    if not is_size(size) or not isinstance(sha, str) or not SHA256.match(sha):
        raise PackError(f"{where}: {path}: needs its size in bytes and its sha256")
    if "only" in item:
        only = item["only"]
        if (
            not isinstance(only, dict)
            or set(only) != set(SYSTEMS)
            or any(only[key] not in known for key, known in SYSTEMS.items())
        ):
            raise PackError(f"{where}: {path}: only is an os and an arch of {SYSTEMS}")
    if "unpack" in item:
        unpack = item["unpack"]
        if (
            not isinstance(unpack, dict)
            or set(unpack) != {"as", "size", "sha256"}
            or unpack["as"] != "bz2"
            or not is_size(unpack["size"])
            or not isinstance(unpack["sha256"], str)
            or not SHA256.match(unpack["sha256"])
        ):
            raise PackError(f'{where}: {path}: unpack is as = "bz2", and the unpacked size and sha256')
    kept = cache / "downloads" / sha
    if kept.is_file() and hashlib.sha256(kept.read_bytes()).hexdigest() == sha:
        data = kept.read_bytes()
    else:
        try:
            data = fetch(url)
        except PackError:
            raise
        except Exception as e:
            raise PackError(f"{where}: couldn't download {url} ({e})") from e
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
        raise PackError(f"{where}: {url} doesn't match its size and sha256")
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_bytes(data)
    if "unpack" in item:
        try:
            whole = bz2.BZ2Decompressor().decompress(data, item["unpack"]["size"] + 1)
        except OSError as e:
            raise PackError(f"{where}: {url} isn't bz2 ({e})") from e
        want = item["unpack"]
        if len(whole) != want["size"] or hashlib.sha256(whole).hexdigest() != want["sha256"]:
            raise PackError(f"{where}: {url} unpacks to something other than unpack says")
    return path, dict(item)


# What a plugin's manifest may ask for beyond the usual limits ([limits]),
# each with raptaboard's largest: memory in MiB, each call's time in ms, its
# saved values in KiB.
LIMITS = {"memory_mb": 512, "call_ms": 1000, "storage_kb": 1024}


def plugin_needs(m: dict, where: str) -> dict:
    """What the manifest `m` needs beyond drawing a widget, shown before
    installing: the tab it fills, whether it holds the mouse, and its
    [limits]. Only what it asks for: a widget plugin's are empty."""
    needs = {}
    tab = m.get("tab")
    if tab is not None:
        if not isinstance(tab, str) or not tab.strip():
            raise PackError(f"{where}: tab is the name of the tab it fills")
        needs["tab"] = tab
    capture = m.get("capture_mouse", False)
    if not isinstance(capture, bool):
        raise PackError(f"{where}: capture_mouse is true or false")
    if capture:
        needs["capture_mouse"] = True
    limits = m.get("limits", {})
    if not isinstance(limits, dict):
        raise PackError(f"{where}: [limits] is a table")
    for key, value in limits.items():
        most = LIMITS.get(key)
        if most is None or isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
            raise PackError(f"{where}: limits are {LIMITS} at most, each a whole number from 1")
        needs[key] = value
    return needs


def plugin_manifest(
    paths: dict[str, Path], folder: Path, file: str, where: str
) -> tuple[str, str, list[str], dict]:
    """The manifest beside a pack's plugin `file` (`alerts.wasm` →
    `alerts.toml`), from the pack's files (`paths`, by name): its file name,
    the plugin's name, the permissions it asks for and its needs
    (`plugin_needs`)."""
    manifest = Path(file).with_suffix(".toml").name
    path = paths.get(manifest)
    if path is None:
        raise PackError(f"{where}: plugin {file} needs its manifest beside it, {manifest}")
    try:
        m = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise PackError(f"{folder.name}/{manifest}: {e}") from e
    name = m.get("name")
    if not isinstance(name, str) or not ID.match(name):
        raise PackError(f"{folder.name}/{manifest}: needs name, lowercase letters, digits and dashes")
    if not isinstance(m.get("api"), str):
        raise PackError(f"{folder.name}/{manifest}: needs api, the plugin interface version")
    asked = m.get("permissions", {})
    if not isinstance(asked, dict):
        raise PackError(f"{folder.name}/{manifest}: [permissions] is a table")
    for key, value in asked.items():
        if key not in PERMISSIONS or not isinstance(value, bool):
            raise PackError(
                f"{folder.name}/{manifest}: permissions are {PERMISSIONS}, each true or false"
            )
    needs = plugin_needs(m, f"{folder.name}/{manifest}")
    return manifest, name, [p for p in PERMISSIONS if asked.get(p)], needs


def field_image(paths: dict[str, Path], file: str, where: str) -> str | None:
    """The image named by a pack's WPILib field JSON `file`, from the pack's
    files (`paths`, by name); `None` if it names none."""
    path = paths.get(file)
    if path is None:
        return None  # The check of the listed files says so.
    try:
        field = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise PackError(f"{where}: {file} isn't JSON: {e}") from e
    size = field.get("field-dimensions") if isinstance(field, dict) else None
    good = isinstance(size, dict) and all(
        isinstance(size.get(k), int | float) and size[k] > 0 for k in ("length", "width")
    )
    if not good or not isinstance(field.get("name"), str):
        raise PackError(f"{where}: {file} isn't a field: it needs a name and field-dimensions")
    image = field.get("field-image")
    if image is None:
        return None
    if not isinstance(image, dict) or not isinstance(image.get("path"), str):
        raise PackError(f"{where}: {file}'s field-image needs a path")
    return image["path"]


def load_pack(folder: Path, fetch: Fetch = http_get, cache: Path = CACHE) -> dict:
    """The pack in `folder` (its pack.toml), checked, with its files' sizes
    and checksums under "files" (and the URL of each from a [[source]])."""
    toml = folder / "pack.toml"
    if not toml.is_file():
        raise PackError(f"{folder.name}: no pack.toml")
    try:
        pack = tomllib.loads(toml.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise PackError(f"{folder.name}/pack.toml: {e}") from e
    where = f"{folder.name}/pack.toml"
    for key in REQUIRED:
        if not isinstance(pack.get(key), str) or not pack[key].strip():
            raise PackError(f"{where}: needs {key}, a non-empty string")
    if pack["id"] != folder.name:
        raise PackError(f"{where}: id {pack['id']!r} must match its folder name")
    if not ID.match(pack["id"]):
        raise PackError(f"{where}: id must be lowercase letters, digits and dashes")
    if "kind" in pack and not isinstance(pack["kind"], str):
        raise PackError(f"{where}: kind is a word saying what it holds, if given")
    for key in ["version", "min_app"]:
        if not VERSION.match(pack[key]):
            raise PackError(f"{where}: {key} must be a version like 1.0.0")
    if not isinstance(pack.get("suggested", False), bool):
        raise PackError(f"{where}: suggested must be true or false")

    if not any(pack.get(section) for section in SECTIONS):
        raise PackError(f"{where}: needs at least one of " + ", ".join(f"[[{s}]]" for s in SECTIONS))
    present = sorted(p.name for p in folder.iterdir() if p.name != "pack.toml")
    for name in present:
        if not (folder / name).is_file():
            raise PackError(f"{folder.name}/{name}: packs hold files only, no folders")
    # Every file the pack has, by name: its own, then its sources'.
    paths = {name: folder / name for name in present}
    urls: dict[str, str] = {}
    sources = pack.get("source", [])
    if not isinstance(sources, list):
        raise PackError(f"{where}: sources are [[source]] tables")
    for source in sources:
        if not isinstance(source, dict):
            raise PackError(f"{where}: sources are [[source]] tables")
        for name, (path, url) in fetch_source(source, where, fetch, cache).items():
            if name in paths:
                raise PackError(f"{where}: {name} is both the pack's own and a source's")
            paths[name] = path
            urls[name] = url
    downloads: dict[str, dict] = {}
    for item in pack.get("download", []):
        if not isinstance(item, dict):
            raise PackError(f"{where}: downloads are [[download]] tables")
        name, entry = fetch_download(item, where, fetch, cache)
        if name in paths or name in downloads:
            raise PackError(f"{where}: {name} is there twice")
        downloads[name] = entry
    used: set[str] = set()
    for section, (_, types) in SECTIONS.items():
        names: set[str] = set()
        for item in pack.get(section, []):
            name, file = item.get("name"), item.get("file")
            if not isinstance(file, str):
                raise PackError(f"{where}: each [[{section}]] needs a file")
            if section == "sound" and (not isinstance(name, str) or not name.strip()):
                raise PackError(f"{where}: each [[sound]] needs a name")
            if name is not None and not isinstance(name, str):
                raise PackError(f"{where}: a [[{section}]]'s name is text")
            if section == "plugin":
                if Path(file).suffix.lower() not in types:
                    raise PackError(f"{where}: {file} isn't a {section} file ({sorted(types)})")
                manifest, plugin_name, permissions, needs = plugin_manifest(
                    paths, folder, file, where
                )
                if name is not None and name != plugin_name:
                    raise PackError(f"{where}: plugin {file} is named {plugin_name!r} in {manifest}")
                name = item["name"] = plugin_name
                item["permissions"] = permissions
                # Always, empty or not: raptaboard holds a plugin to the needs
                # its catalog gave (a catalog before needs gave none).
                item["needs"] = needs
                used.add(manifest)
            label = name or file
            if section == "decoder":
                if name != "h264":
                    raise PackError(f'{where}: a [[decoder]]\'s name is "h264"')
                # One name for every kind of computer's; the files differ.
                label = file
            if label in names:
                raise PackError(f"{where}: two {section}s are named {label!r}")
            names.add(label)
            if Path(file).suffix.lower() not in types:
                raise PackError(f"{where}: {file} isn't a {section} file ({sorted(types)})")
            used.add(file)
            if section == "field" and (image := field_image(paths, file, where)):
                used.add(image)

    listed = sorted(used | set(pack.get("files", [])))
    if missing := sorted(set(listed) - set(paths) - set(downloads)):
        raise PackError(f"{where}: lists files that aren't there: {missing}")
    if extra := sorted((set(paths) | set(downloads)) - set(listed)):
        raise PackError(f"{where}: has files it doesn't list (add them to files): {extra}")
    for name in listed:
        if not FILE.match(name):
            raise PackError(f"{where}: {name!r}: file names are letters, digits, . _ -")

    pack["files"] = [
        downloads[name]
        if name in downloads
        else {
            "path": name,
            "size": paths[name].stat().st_size,
            "sha256": hashlib.sha256(paths[name].read_bytes()).hexdigest(),
            **({"url": urls[name]} if name in urls else {}),
        }
        for name in listed
    ]
    pack["source"] = sources
    return pack


def load_packs(packs: Path, fetch: Fetch = http_get, cache: Path = CACHE) -> list[dict]:
    """Every pack under `packs`, checked, in id order. Two packs may give a
    sound the same name (or a built-in one's): raptaboard layers them, the
    newest install winning."""
    folders = sorted(p for p in packs.iterdir() if p.is_dir()) if packs.is_dir() else []
    return [load_pack(f, fetch, cache) for f in folders]


def check_channel(packs: list[dict], tag: str) -> None:
    """A release catalog (`tag` without a `-`) takes nothing from a
    pre-release: every [[source]]'s tag must be a release's too."""
    if is_prerelease(tag):
        return
    for pack in packs:
        for source in pack.get("source", []):
            if is_prerelease(source["tag"]):
                raise PackError(
                    f"{pack['id']}: {source['repo']} {source['tag']} is a pre-release; "
                    f"release catalog {tag} takes only releases (tag {tag}-pre.N to publish it early)"
                )


def asset_name(pack: dict, path: str) -> str:
    """The release asset a pack file is published as: `fan-clips.fire1.mp3`."""
    return f"{pack['id']}.{path}"


def catalog(packs: list[dict], tag: str, repo: str = REPO) -> dict:
    """The catalog for `packs` published as release `tag` of `repo`."""
    base = f"https://github.com/{repo}/releases/download/{tag}"
    out = []
    for pack in packs:
        entry = {key: pack[key] for key in REQUIRED}
        if pack.get("kind"):
            entry["kind"] = pack["kind"]
        entry["suggested"] = pack.get("suggested", False)
        for section, (key, _) in SECTIONS.items():
            items = [
                {k: item[k] for k in ("name", "file", "permissions", "needs") if k in item}
                for item in pack.get(section, [])
            ]
            if items:
                entry[key] = items
        entry["files"] = [
            {**f, "url": f.get("url") or f"{base}/{asset_name(pack, f['path'])}"}
            for f in pack["files"]
        ]
        out.append(entry)
    return {"format": FORMAT, "release": tag, "packs": out}


def build(
    packs_dir: Path,
    out: Path,
    tag: str,
    repo: str = REPO,
    fetch: Fetch = http_get,
    cache: Path = CACHE,
) -> dict:
    """Write `out`: each pack's own files as release assets, and
    catalog.json (a source's files stay in their own releases)."""
    packs = load_packs(packs_dir, fetch, cache)
    check_channel(packs, tag)
    out.mkdir(parents=True, exist_ok=True)
    for pack in packs:
        for f in pack["files"]:
            if "url" not in f:
                shutil.copyfile(packs_dir / pack["id"] / f["path"], out / asset_name(pack, f["path"]))
    cat = catalog(packs, tag, repo)
    (out / "catalog.json").write_text(json.dumps(cat, indent=2) + "\n", encoding="utf-8")
    return cat


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only check the packs")
    parser.add_argument("--tag", help="the release tag the catalog points at, like v1")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--cache", type=Path, default=CACHE, help="where source files are kept")
    args = parser.parse_args()
    try:
        if args.check:
            packs = load_packs(ROOT / "packs", cache=args.cache)
            print(f"{len(packs)} packs are fine: {', '.join(p['id'] for p in packs)}")
            return 0
        if not args.tag:
            parser.error("--tag is needed unless --check")
        cat = build(ROOT / "packs", args.out, args.tag, args.repo, cache=args.cache)
        print(f"catalog {args.tag}: {len(cat['packs'])} packs into {args.out}")
        return 0
    except PackError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
