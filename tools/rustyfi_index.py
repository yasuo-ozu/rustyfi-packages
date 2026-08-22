#!/usr/bin/env python3
"""Build rustyfi's static package index out of one or more upstream repositories.

Three subcommands, the first two deliberately kept apart:

  fetch     -- the only step that touches the network. Clones every enabled
               source of `sources.toml` into `<work>/<id>/` and records what
               happened in `<work>/fetch-status.json`.
  build     -- pure transform: reads `<work>/<id>/`, writes the publishable site
               to `<out>/`. Never opens a socket, so the whole normalisation can
               be exercised offline against the checked-in `fixtures/` tree
               (which is laid out exactly like a `<work>/` directory).
  selftest  -- runs `build` against `fixtures/` plus a set of synthetic
               edge-case sources and asserts the results, so a maintainer can
               check the generator without CI and without a network.

The machine-readable half of the output is the index format
`rustyfi-satyrographos`'s `registry.rs` documents: `<out>/packages/<name>.toml`
holding an optional `description` plus `[versions."<v>"]` tables carrying
`tarball_url` and `sha256`/`sha512`. A rustyfi client configured with
`kind = "sparse"` GETs exactly `<base>/packages/<name>.toml`, one package at a
time, so that path is a contract and not a layout preference.

Keys that reader does not model — `author`, `homepage`, `opam-package`, and
`source` on each version — ride along for the site and for provenance. Safe
because `registry.rs`'s `PackageIndex`/`VersionEntry` declare no
`deny_unknown_fields`: serde ignores what it was not asked about. Adding a key
those structs DO name would be a different matter, and is not what happens here.

Standard library only (`tomllib` needs Python 3.11): the repository this script
lives in is published on its own and must not carry a dependency install into
the cron that regenerates it.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

if sys.version_info < (3, 11):
    # Said here rather than letting `import tomllib` raise: the requirement is
    # one stdlib module, and a ModuleNotFoundError does not say so.
    raise SystemExit(
        f"python 3.11+ required (for tomllib); this is {sys.version.split()[0]}"
    )

import tomllib  # noqa: E402  (guarded immediately above)
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# `sha256`/`sha512` hex, lowercased before comparison by the client.
_HEX = re.compile(r"\A[0-9a-fA-F]+\Z")

# A package name becomes a file name (`packages/<name>.toml`) and a URL path
# segment, so an upstream directory called `../../etc` must never reach either.
# Anchored and conservative: every real Satyrographos id fits it.
_SAFE_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._+-]*\Z")

# Digest algorithms an opam `checksum:` may declare that this index will
# publish. md5 is parsed by nobody here: the client verifies sha256 or sha512
# and nothing else, so recording an md5 would look like a guarantee it is not.
_DIGEST_ALGOS = ("sha256", "sha512")

# A clone that never returns would hang the cron until GitHub's own job
# timeout; failing at 10 minutes reports a partial index instead.
_CLONE_TIMEOUT_SECS = 600


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """One upstream repository, as declared by a `[[source]]` table."""

    id: str
    kind: str  # "opam" | "native"
    url: str
    branch: str | None
    # Lower number wins a name/version collision. Explicit so precedence never
    # depends on the order `sources.toml` happens to list its tables in, nor on
    # the order a directory walk returns files.
    priority: int
    # A source that is unreachable fails the whole build instead of being
    # skipped. The Satyrographos repository is the index's reason to exist;
    # publishing a site without it would silently drop every package a user
    # has.
    required: bool
    # opam only: `satysfi-xpath` is published as library `xpath`.
    strip_prefix: str
    title: str
    homepage: str

    @property
    def label(self) -> str:
        return self.title or self.id


def load_sources(path: Path, url_overrides: dict[str, str] | None = None) -> list[Source]:
    """Read `sources.toml`, applying `--source-url ID=URL` overrides.

    The override exists because the rustyfi-native repository's location is not
    settled: the workflow takes it as an input so it can be pointed somewhere
    else without a commit to this file.
    """
    overrides = dict(url_overrides or {})
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    out: list[Source] = []
    seen: set[str] = set()
    for raw in data.get("source", []):
        sid = str(raw["id"])
        if sid in seen:
            raise SystemExit(f"{path}: duplicate source id {sid!r}")
        seen.add(sid)
        if not raw.get("enabled", True):
            continue
        kind = str(raw["kind"])
        if kind not in ("opam", "native"):
            raise SystemExit(f"{path}: source {sid!r} has unknown kind {kind!r}")
        url = str(overrides.pop(sid, raw.get("url", "")))
        out.append(
            Source(
                id=sid,
                kind=kind,
                url=url,
                branch=raw.get("branch"),
                priority=int(raw.get("priority", 100)),
                required=bool(raw.get("required", False)),
                strip_prefix=str(raw.get("strip_prefix", "")),
                title=str(raw.get("title", "")),
                homepage=str(raw.get("homepage", url)),
            )
        )
    if overrides:
        # A typo'd id would otherwise be silently ignored and the run would
        # publish the default URL while reporting success.
        raise SystemExit(
            f"{path}: --source-url names unknown source id(s): {', '.join(sorted(overrides))}"
        )
    # Sorted once, here: every later loop over sources inherits the precedence
    # order, so no caller can accidentally resolve a collision by walk order.
    out.sort(key=lambda s: (s.priority, s.id))
    return out


def parse_url_overrides(items: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in items or []:
        sid, sep, url = item.partition("=")
        if not sep or not sid.strip():
            raise SystemExit(f"--source-url expects ID=URL, got {item!r}")
        url = url.strip()
        # An empty value is how the workflow says "the input was left blank";
        # treating it as "no override" keeps `sources.toml` authoritative.
        if url:
            overrides[sid.strip()] = url
    return overrides


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass
class Release:
    version: str
    tarball_url: str
    sha256: str | None
    sha512: str | None
    dependencies: dict[str, str] = field(default_factory=dict)
    source_id: str = ""


@dataclass
class Package:
    name: str
    description: str | None = None
    author: str | None = None
    opam_package: str | None = None
    homepage: str | None = None
    # Human-facing metadata, read from the newest version's opam. Each is
    # optional because upstream declares them inconsistently, and an absent
    # field is shown as absent rather than guessed at.
    license: str | None = None
    bug_reports: str | None = None
    dev_repo: str | None = None
    # A link to the manual as a PDF in the upstream repository, when one can be
    # found at the released tag. Discovered, never declared: opam has a `doc:`
    # field but the Satyrographos corpus does not use it.
    rendered_doc: str | None = None
    releases: dict[str, Release] = field(default_factory=dict)
    source_ids: list[str] = field(default_factory=list)

    def latest(self) -> Release | None:
        if not self.releases:
            return None
        return self.releases[max(self.releases, key=version_key)]


def version_key(v: str) -> tuple:
    """Natural-order sort key.

    Satyrographos versions are not semver — `0.0.11-22-gc2cbc482` and
    `0.0.3+dev2019.02.10` are real ones — so compare digit runs numerically and
    the text between them lexically, which orders `0.0.11` above `0.0.7`
    without pretending to understand opam's own version algebra. Each chunk
    carries a type tag so a numeric run is never compared against a textual
    one.
    """
    parts: list[tuple[int, object]] = []
    for chunk in re.findall(r"\d+|\D+", v):
        if chunk.isdigit():
            parts.append((1, int(chunk)))
        else:
            parts.append((0, chunk))
    return tuple(parts)


@dataclass
class SourceResult:
    """What one source contributed, plus why it contributed nothing."""

    source: Source
    packages: dict[str, Package] = field(default_factory=dict)
    available: bool = True
    detail: str = ""
    commit: str | None = None
    skipped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# fetch: the only networked step
# ---------------------------------------------------------------------------


def run_git(args: list[str], cwd: Path | None = None, timeout: int | None = None):
    # A missing/private/renamed remote must FAIL, not sit at a credential
    # prompt: an unattended cron has no terminal to answer one, and git's
    # default is to ask.
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/usr/bin/true")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=timeout,
    )


def git_failure_detail(proc) -> str:
    """The one line of a failed `git clone` worth putting in the build log.

    Not the last line: git's "repository not found" ends four lines later on
    `and the repository exists.`, which read alone says the opposite of what
    happened. The diagnosis is the first `ERROR:`/`fatal:`/`remote:` line.
    """
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
    if not lines:
        return "git clone failed"
    tagged = [ln for ln in lines if ln.split(":", 1)[0].lower() in ("error", "fatal", "remote")]
    return (tagged[0] if tagged else lines[0])[:200]


def fetch_source(src: Source, work: Path, log) -> dict:
    """Shallow-clone `src` into `<work>/<id>`; never raises for a bad remote.

    A source that will not clone is reported (and, if `required`, fails the run
    in `cmd_fetch`) rather than leaving an empty directory that `build` would
    read as "this repository has no packages".
    """
    dest = work / src.id
    if not src.url:
        return {"id": src.id, "ok": False, "detail": "no url configured"}
    if dest.exists():
        shutil.rmtree(dest)
    args = ["clone", "--depth", "1", "--quiet"]
    if src.branch:
        args += ["--branch", src.branch]
    args += [src.url, str(dest)]
    log(f"fetch  {src.id}: git clone {src.url}" + (f" ({src.branch})" if src.branch else ""))
    try:
        proc = run_git(args, timeout=_CLONE_TIMEOUT_SECS)
    except subprocess.TimeoutExpired:
        if dest.exists():
            shutil.rmtree(dest)
        return {"id": src.id, "ok": False, "detail": f"git clone timed out after {_CLONE_TIMEOUT_SECS}s"}
    if proc.returncode != 0:
        detail = git_failure_detail(proc)
        if dest.exists():
            shutil.rmtree(dest)
        return {"id": src.id, "ok": False, "detail": detail}
    head = run_git(["rev-parse", "HEAD"], cwd=dest)
    commit = head.stdout.strip() if head.returncode == 0 else None
    # The clone is only ever read as a file tree from here on; dropping `.git`
    # keeps the CI workspace (and the artifact upload, should anyone point it
    # at `work/`) from carrying a repository's whole object store.
    shutil.rmtree(dest / ".git", ignore_errors=True)
    return {"id": src.id, "ok": True, "detail": "", "commit": commit}


def cmd_fetch(args, log) -> int:
    sources = load_sources(Path(args.config), parse_url_overrides(args.source_url))
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    statuses = []
    hard_failures = []
    for src in sources:
        if args.only and src.id not in args.only:
            continue
        status = fetch_source(src, work, log)
        statuses.append(status)
        if status["ok"]:
            log(f"fetch  {src.id}: OK ({status.get('commit') or 'no commit'})")
        else:
            level = "ERROR" if src.required else "SKIP"
            log(f"fetch  {src.id}: {level} - {status['detail']}")
            if src.required:
                hard_failures.append(src.id)
    (work / "fetch-status.json").write_text(
        json.dumps(
            {"fetched_at": datetime.now(timezone.utc).isoformat(), "sources": statuses},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if hard_failures:
        log(f"fetch: required source(s) unavailable: {', '.join(hard_failures)}")
        return 1
    return 0


# ---------------------------------------------------------------------------
# transform: opam repository -> packages
# ---------------------------------------------------------------------------


def opam_field(text: str, name: str) -> str | None:
    """The first `name: "…"` value at the top level of an opam file."""
    values = opam_field_values(text, name)
    return values[0] if values else None


def opam_field_values(text: str, name: str) -> list[str]:
    """Every string of the first top-level `name:` field.

    opam spells a list-valued field two ways and the repository uses both:
    `authors: "A"` and `authors: [ "A" "B" ]`, the latter usually spanning
    lines. A reader that only looks at the field's own line returns NOTHING for
    the second, silently — which is how a package would quietly lose its
    authorship rather than fail visibly. `startswith` keeps the match at column
    zero, so a `checksum:` nested inside a `url { … }` block is never mistaken
    for a top-level field of the same name.
    """
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.startswith(name):
            tail = text[offset + len(name):]
            if tail.lstrip().startswith("["):
                block = opam_bracket_block(tail)
                if block is not None:
                    return opam_strings(block)
            value = opam_string(line[len(name):])
            if value is not None:
                return [value]
        offset += len(line)
    return []


def opam_bracket_block(text: str) -> str | None:
    """The inside of the first `[ … ]`, bracket-counted and quote-aware.

    Counted rather than "up to the first `]`" for the same reason
    `opam_url_block` counts braces, and strings are skipped whole so a bracket
    inside an author's name cannot close the list early.
    """
    start = text.find("[")
    if start < 0:
        return None
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if c == '"':
            found = opam_string_at(text, i)
            if found is None:
                return None
            i = found[1]
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return text[start + 1: i]
        i += 1
    return None


def opam_strings(text: str) -> list[str]:
    """Every `"…"` in `text`, in order."""
    out: list[str] = []
    i = 0
    while True:
        found = opam_string_at(text, i)
        if found is None:
            return out
        value, i = found
        out.append(value)


def opam_string(text: str) -> str | None:
    found = opam_string_at(text)
    return found[0] if found else None


def opam_string_at(text: str, start: int = 0) -> tuple[str, int] | None:
    """The first `"…"` at or after `start`, as `(value, index just past it)`.

    The end offset is what lets a caller keep scanning; it cannot be derived
    from the value's length, because an escape shrinks on decoding.
    """
    open_at = text.find('"', start)
    if open_at < 0:
        return None
    out = []
    i = open_at + 1
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
            i += 2
            continue
        if c == '"':
            return "".join(out), i + 1
        out.append(c)
        i += 1
    return None


def opam_authors(text: str) -> str | None:
    """`authors:` as one display string, or `None` when the file declares none.

    Deliberately NOT backfilled from `maintainer:`. The two fields name
    different roles — `satysfi-dist` is authored by `gfngfn` and maintained by
    the repository's own curator — so printing a maintainer under a heading
    that says "author" would attribute a package to someone who did not write
    it, and a consumer of this index has no way to tell which role it got. An
    absent `author` key says "upstream did not declare one", which is true;
    surfacing maintainership honestly would take its own `maintainer` field.
    """
    values = [v.strip() for v in opam_field_values(text, "authors:") if v.strip()]
    return ", ".join(values) or None


def opam_url_block(text: str) -> tuple[str, str | None, str | None] | None:
    """`url { src: … checksum: [ "sha512=…" ] }` as `(url, sha256, sha512)`.

    Brace-counted rather than "up to the first `}`", so a block that ever grows
    a nested table does not silently truncate to a checksum-less entry. `\\burl`
    keeps the `extra-source "…" { archive: … }` blocks a font package carries
    from being mistaken for the package's own source.

    `None` when the block names no downloadable archive — `satysfi-dist`'s
    newer entries carry `url { git: … }`, which is a repository to build from
    and not something a client can fetch and checksum.
    """
    match = re.search(r"(?:\A|\n)\s*url\s*\{", text)
    if not match:
        return None
    depth = 1
    i = match.end()
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    block = text[match.end(): i - 1]
    url = None
    for key in ("src:", "archive:"):
        at = block.find(key)
        if at >= 0:
            url = opam_string(block[at + len(key):])
            if url:
                break
    if not url:
        return None
    digests = {}
    for token in re.findall(r'"([^"]*)"', block):
        algo, sep, value = token.partition("=")
        # Keyed on the algorithms this index publishes, so a `src:` URL that
        # happens to carry a `?x=y` query never lands in the digest table.
        if sep and algo.strip() in _DIGEST_ALGOS:
            digests[algo.strip()] = value.strip()
    return url, digests.get("sha256"), digests.get("sha512")


def valid_digest(value: str | None) -> bool:
    return bool(value) and bool(_HEX.match(value or ""))


def read_opam_source(src: Source, root: Path, log) -> SourceResult:
    result = SourceResult(source=src)
    pkg_root = root / "packages"
    if not pkg_root.is_dir():
        result.available = False
        result.detail = f"{pkg_root} does not exist"
        return result
    for opam_dir in sorted(p for p in pkg_root.iterdir() if p.is_dir()):
        opam_id = opam_dir.name
        name = opam_id
        if src.strip_prefix:
            if not opam_id.startswith(src.strip_prefix):
                # `satysfi`, `satyrographos`, `conf-*`: tooling this index does
                # not distribute, not SATySFi libraries.
                continue
            name = opam_id[len(src.strip_prefix):]
        if not _SAFE_NAME.match(name):
            result.skipped.append(f"{opam_id}: unsafe package name {name!r}")
            continue
        pkg = Package(name=name, opam_package=opam_id, source_ids=[src.id])
        for version_dir in sorted(p for p in opam_dir.iterdir() if p.is_dir()):
            opam_file = version_dir / "opam"
            if not opam_file.is_file():
                continue
            # opam keys a release by this directory, and the convention is
            # `<id>.<version>`. A directory that does not follow it is NOT a
            # release of this package, so refuse it rather than falling back to
            # the whole directory name — that fallback published a package at
            # an invented version (`wrong-name.1.0.0`), which a client would
            # then be asked to pin. Upstream always names these correctly, so
            # the fallback only ever fired on a mistake.
            if not version_dir.name.startswith(opam_id + "."):
                result.skipped.append(
                    f"{opam_id}/{version_dir.name}: version directory is not "
                    f"named `{opam_id}.<version>`"
                )
                continue
            version = version_dir.name[len(opam_id) + 1:]
            if not version:
                result.skipped.append(
                    f"{opam_id}/{version_dir.name}: names no version after `{opam_id}.`"
                )
                continue
            text = opam_file.read_text(encoding="utf-8", errors="replace")
            url = opam_url_block(text)
            if url is None:
                # A `conf-*`-shaped or git-only entry has no archive at all;
                # there is nothing a client could download.
                result.skipped.append(f"{opam_id}.{version}: no downloadable url block")
                continue
            tarball, sha256, sha512 = url
            if not valid_digest(sha256) and not valid_digest(sha512):
                result.skipped.append(f"{opam_id}.{version}: no sha256/sha512 checksum")
                continue
            pkg.releases[version] = Release(
                version=version,
                tarball_url=tarball,
                sha256=sha256 if valid_digest(sha256) else None,
                sha512=sha512 if valid_digest(sha512) else None,
                # opam `depends:` is deliberately NOT translated: it names
                # dependencies by opam id and constrains them in a grammar
                # (`&`/`|`, filters) that this index's `dependencies` table
                # cannot express. `registry.rs`'s `opam_index` doc gives the
                # same reasoning for the client-side reader.
                source_id=src.id,
            )
        if not pkg.releases:
            result.skipped.append(f"{opam_id}: no installable version")
            continue
        # Description/homepage/author of the NEWEST installable version, not of
        # whichever directory the walk happened to see last.
        newest = pkg.latest()
        assert newest is not None
        newest_opam = opam_dir / f"{opam_id}.{newest.version}" / "opam"
        if newest_opam.is_file():
            text = newest_opam.read_text(encoding="utf-8", errors="replace")
            pkg.description = opam_field(text, "synopsis:")
            pkg.homepage = opam_field(text, "homepage:")
            pkg.author = opam_authors(text)
            # `license:` takes opam's list form too (dual-licensed packages),
            # so it goes through the same reader `authors:` does.
            licenses = [v.strip() for v in opam_field_values(text, "license:") if v.strip()]
            pkg.license = ", ".join(licenses) if licenses else None
            pkg.bug_reports = opam_field(text, "bug-reports:")
            pkg.dev_repo = opam_field(text, "dev-repo:")
        result.packages[pkg.name] = pkg
    log(
        f"build  {src.id}: {len(result.packages)} package(s), "
        f"{len(result.skipped)} entry/entries skipped"
    )
    return result


# ---------------------------------------------------------------------------
# transform: native rustyfi repository -> packages
# ---------------------------------------------------------------------------


def read_native_source(src: Source, root: Path, log) -> SourceResult:
    """A rustyfi-native repository already publishes the index format.

    `packages/<name>.toml` is read, validated and re-emitted rather than copied,
    so a malformed hand-written entry is rejected here (with the file named)
    instead of reaching a client as a parse error at install time.
    """
    result = SourceResult(source=src)
    pkg_root = root / "packages"
    if not pkg_root.is_dir():
        result.available = False
        result.detail = f"{pkg_root} does not exist"
        return result
    for path in sorted(pkg_root.glob("*.toml")):
        name = path.stem
        if not _SAFE_NAME.match(name):
            result.skipped.append(f"{path.name}: unsafe package name {name!r}")
            continue
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            result.skipped.append(f"{path.name}: not valid TOML ({exc})")
            continue
        pkg = Package(
            name=name,
            description=str_or_none(data.get("description")),
            author=str_or_none(data.get("author")),
            homepage=str_or_none(data.get("homepage")),
            source_ids=[src.id],
        )
        versions = data.get("versions")
        if not isinstance(versions, dict):
            result.skipped.append(f"{path.name}: no [versions] table")
            continue
        for version, entry in sorted(versions.items()):
            if not isinstance(entry, dict):
                result.skipped.append(f'{path.name}: [versions."{version}"] is not a table')
                continue
            tarball = str_or_none(entry.get("tarball_url"))
            sha256 = str_or_none(entry.get("sha256"))
            sha512 = str_or_none(entry.get("sha512"))
            if not tarball:
                result.skipped.append(f"{path.name}: version {version} has no tarball_url")
                continue
            if not valid_digest(sha256) and not valid_digest(sha512):
                result.skipped.append(f"{path.name}: version {version} has no sha256/sha512")
                continue
            deps = {}
            raw_deps = entry.get("dependencies")
            if isinstance(raw_deps, dict):
                deps = {str(k): str(v) for k, v in sorted(raw_deps.items())}
            pkg.releases[version] = Release(
                version=version,
                tarball_url=tarball,
                sha256=sha256 if valid_digest(sha256) else None,
                sha512=sha512 if valid_digest(sha512) else None,
                dependencies=deps,
                source_id=src.id,
            )
        if not pkg.releases:
            result.skipped.append(f"{path.name}: no usable version")
            continue
        result.packages[pkg.name] = pkg
    log(
        f"build  {src.id}: {len(result.packages)} package(s), "
        f"{len(result.skipped)} entry/entries skipped"
    )
    return result


def str_or_none(value) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------


def merge(results: list[SourceResult], log) -> dict[str, Package]:
    """Union of every source's packages, resolved by declared precedence.

    `results` arrives in `load_sources`' (priority, id) order, so "first writer
    wins" IS the precedence rule; a later source only contributes versions the
    winner does not publish. Merging at version granularity keeps a native
    package that pins one build from hiding the ten releases the Satyrographos
    repository has for the same name — and every emitted `[versions."v"]`
    records the `source` it came from, so a mixed entry stays auditable.
    """
    merged: dict[str, Package] = {}
    for result in results:
        if not result.available:
            continue
        for name, pkg in sorted(result.packages.items()):
            existing = merged.get(name)
            if existing is None:
                merged[name] = pkg
                continue
            existing.source_ids.append(result.source.id)
            for version, release in sorted(pkg.releases.items()):
                if version in existing.releases:
                    log(
                        f"merge  {name} {version}: kept {existing.releases[version].source_id}, "
                        f"dropped {release.source_id} (lower precedence)"
                    )
                    continue
                existing.releases[version] = release
            if existing.description is None:
                existing.description = pkg.description
            if existing.author is None:
                existing.author = pkg.author
            if existing.homepage is None:
                existing.homepage = pkg.homepage
            if existing.opam_package is None:
                existing.opam_package = pkg.opam_package
            if existing.license is None:
                existing.license = pkg.license
            if existing.bug_reports is None:
                existing.bug_reports = pkg.bug_reports
            if existing.dev_repo is None:
                existing.dev_repo = pkg.dev_repo
    return merged


# ---------------------------------------------------------------------------
# emit
# ---------------------------------------------------------------------------


def toml_string(value: str) -> str:
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    out = out.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    out = "".join(c if c >= " " else f"\\u{ord(c):04x}" for c in out)
    return f'"{out}"'


def package_toml(pkg: Package) -> str:
    lines = [
        "# Generated by rustyfi-packages - do not edit by hand.",
        '# Index format: rustyfi-satyrographos registry.rs (`kind = "sparse"`).',
    ]
    if pkg.description:
        lines.append(f"description = {toml_string(pkg.description)}")
    if pkg.author:
        lines.append(f"author = {toml_string(pkg.author)}")
    if pkg.license:
        lines.append(f"license = {toml_string(pkg.license)}")
    if pkg.homepage:
        lines.append(f"homepage = {toml_string(pkg.homepage)}")
    if pkg.opam_package and pkg.opam_package != pkg.name:
        lines.append(f"opam-package = {toml_string(pkg.opam_package)}")
    for version in sorted(pkg.releases, key=version_key):
        release = pkg.releases[version]
        lines.append("")
        lines.append(f"[versions.{toml_string(version)}]")
        lines.append(f"tarball_url = {toml_string(release.tarball_url)}")
        if release.sha256:
            lines.append(f"sha256 = {toml_string(release.sha256.lower())}")
        if release.sha512:
            lines.append(f"sha512 = {toml_string(release.sha512.lower())}")
        if release.source_id:
            lines.append(f"source = {toml_string(release.source_id)}")
        if release.dependencies:
            lines.append("")
            lines.append(f"[versions.{toml_string(version)}.dependencies]")
            for dep, constraint in release.dependencies.items():
                lines.append(f"{toml_string(dep)} = {toml_string(constraint)}")
    return "\n".join(lines) + "\n"


def write_package_files(packages: dict[str, Package], out: Path) -> None:
    pkg_dir = out / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for name, pkg in sorted(packages.items()):
        text = package_toml(pkg)
        # Self-check: an index a client cannot parse is the failure that
        # matters, and a description carrying a quote or a backslash is the
        # realistic way to produce one.
        parsed = tomllib.loads(text)
        emitted = set(parsed.get("versions", {}))
        if emitted != set(pkg.releases):
            raise SystemExit(f"{name}.toml: re-parse lost versions {set(pkg.releases) - emitted}")
        (pkg_dir / f"{name}.toml").write_text(text, encoding="utf-8")


def write_listing(packages: dict[str, Package], out: Path, meta: dict) -> None:
    """A whole-index listing, which the per-package sparse format has no room for.

    A sparse client GETs one package at a time and therefore cannot enumerate
    (`registry::all_package_names` refuses for `Sparse`); this file is what any
    tool — the site's own filter box today, a listing-aware client later —
    reads instead. It sits at the index ROOT rather than inside `packages/`, so
    a clone used as a plain-directory index does not see a package called
    `index`.
    """
    rows = []
    for name, pkg in sorted(packages.items()):
        latest = pkg.latest()
        rows.append(
            {
                "name": name,
                "description": pkg.description,
                "author": pkg.author,
                "version": latest.version if latest else "",
                "versions": sorted(pkg.releases, key=version_key, reverse=True),
                "sources": pkg.source_ids,
                "opam_package": pkg.opam_package,
                "homepage": pkg.homepage,
            }
        )
    (out / "index.json").write_text(
        json.dumps({"generated_at": meta["generated_at"], "packages": rows}, indent=1) + "\n",
        encoding="utf-8",
    )
    lines = [
        "# Generated by rustyfi-packages - the whole-index listing.",
        f"generated_at = {toml_string(meta['generated_at'])}",
    ]
    for row in rows:
        lines.append("")
        lines.append("[[packages]]")
        lines.append(f"name = {toml_string(row['name'])}")
        lines.append(f"version = {toml_string(row['version'])}")
        if row["description"]:
            lines.append(f"description = {toml_string(row['description'])}")
        if row["author"]:
            lines.append(f"author = {toml_string(row['author'])}")
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    (out / "index.toml").write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# emit: the human-readable half
# ---------------------------------------------------------------------------

STYLE = """\
:root { color-scheme: light dark; --fg: #1c1c1c; --bg: #fdfdfc; --muted: #5d5d5d;
        --line: #dcdcd6; --accent: #7a3e00; --code-bg: #f2f1ec; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e6e6e3; --bg: #16171a; --muted: #a2a2a0; --line: #33343a;
          --accent: #ffab5e; --code-bg: #202127; }
}
* { box-sizing: border-box; }
body { margin: 0 auto; padding: 2rem 1.2rem 4rem; max-width: 54rem; background: var(--bg);
       color: var(--fg); font: 16px/1.6 system-ui, "Segoe UI", Helvetica, sans-serif; }
a { color: var(--accent); }
h1 { font-size: 1.6rem; margin: 0 0 .3rem; }
h2 { font-size: 1.1rem; margin: 2rem 0 .6rem; }
p.lede { color: var(--muted); margin-top: 0; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .87em; }
pre { background: var(--code-bg); padding: .8rem 1rem; border-radius: 6px; overflow-x: auto; }
input[type=search] { width: 100%; padding: .55rem .7rem; font-size: 1rem; border-radius: 6px;
                     border: 1px solid var(--line); background: var(--bg); color: var(--fg); }
table { border-collapse: collapse; width: 100%; margin-top: .8rem; }
th, td { text-align: left; padding: .45rem .5rem; border-bottom: 1px solid var(--line);
         vertical-align: top; }
th { font-size: .78rem; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
td.v { white-space: nowrap; color: var(--muted); }
p.byline { color: var(--muted); font-size: .9rem; margin: -.4rem 0 .8rem; }
dl.meta {
  display: grid; grid-template-columns: max-content 1fr; gap: .3rem .9rem;
  margin: .9rem 0 1.2rem; font-size: .92rem; align-items: baseline;
}
@media (max-width: 560px) { dl.meta { grid-template-columns: 1fr; gap: .1rem .9rem; } }
dl.meta dt { color: var(--muted); }
dl.meta dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.tag { display: inline-block; font-size: .72rem; padding: .05rem .4rem; border: 1px solid var(--line);
       border-radius: 999px; color: var(--muted); }
footer { margin-top: 3rem; padding-top: 1rem; border-top: 1px solid var(--line);
         color: var(--muted); font-size: .85rem; }
.warn { border-left: 3px solid var(--accent); padding: .5rem .8rem; background: var(--code-bg);
        border-radius: 0 6px 6px 0; }
.warn ul { margin: .4rem 0 0; }
.wrap { overflow-x: auto; }
"""


def page(title: str, body: str, depth: int = 0) -> str:
    up = "../" * depth
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="stylesheet" href="{up}style.css">
</head>
<body>
{body}
</body>
</html>
"""


def write_site(packages: dict[str, Package], results: list[SourceResult], out: Path, meta: dict) -> None:
    (out / "style.css").write_text(STYLE, encoding="utf-8")
    # Pages serves the uploaded artifact verbatim, but a repository someone
    # later serves from a branch would run Jekyll and drop `_`-prefixed paths.
    (out / ".nojekyll").write_text("", encoding="utf-8")

    rows = []
    for name, pkg in sorted(packages.items()):
        latest = pkg.latest()
        desc = html.escape(pkg.description or "")
        who = html.escape(pkg.author or "")
        rows.append(
            f'<tr data-name="{html.escape(name)}" data-desc="{desc.lower()}" '
            f'data-author="{who.lower()}">'
            f'<td><a href="package/{html.escape(name)}.html">{html.escape(name)}</a></td>'
            f'<td class="v">{html.escape(latest.version if latest else "")}</td>'
            f"<td>{desc}</td></tr>"
        )

    unavailable = [r for r in results if not r.available]
    warning = ""
    if unavailable:
        items = "".join(
            f"<li><code>{html.escape(r.source.id)}</code> — {html.escape(r.detail)}</li>"
            for r in unavailable
        )
        warning = (
            '<div class="warn"><p><strong>Partial index.</strong> These sources '
            f"contributed nothing to this build:</p><ul>{items}</ul></div>"
        )

    source_rows = "".join(
        f"<tr><td><code>{html.escape(r.source.id)}</code></td>"
        f"<td>{html.escape(r.source.label)}</td>"
        f"<td class=\"v\">{'ok' if r.available else 'unavailable'}</td>"
        f'<td class="v">{len(r.packages)}</td></tr>'
        for r in results
    )

    body = f"""<h1>rustyfi packages</h1>
<p class="lede">A static package index for
<a href="https://github.com/yasuo-ozu/rustyfi">rustyfi</a>, regenerated from its
upstream repositories. {len(packages)} package(s).</p>
{warning}
<h2>Use it</h2>
<p>Add to <code>~/.config/rustyfi/config.toml</code>:</p>
<pre><code>[[registry]]
url = "{html.escape(meta['base_url'])}"
kind = "sparse"</code></pre>
<p>then <code>rustyfi install <em>NAME</em></code> resolves against
<code>{html.escape(meta['base_url'])}/packages/<em>NAME</em>.toml</code>.
A sparse index has no listing endpoint, so <code>rustyfi search</code> cannot
enumerate it — filter the table below instead.</p>
<h2>Packages</h2>
<input type="search" id="filter" placeholder="Filter by name, author or description…" autocomplete="off">
<div class="wrap"><table><thead><tr><th>Package</th><th>Latest</th><th>Description</th></tr></thead>
<tbody id="rows">{''.join(rows)}</tbody></table></div>
<h2>Sources</h2>
<div class="wrap"><table><thead><tr><th>Id</th><th>Repository</th><th>Status</th><th>Packages</th></tr></thead>
<tbody>{source_rows}</tbody></table></div>
<footer>Generated {html.escape(meta['generated_at'])}.
Machine-readable: <a href="index.json">index.json</a>, <a href="index.toml">index.toml</a>,
<a href="build-info.json">build-info.json</a>, <code>packages/&lt;name&gt;.toml</code>.</footer>
<script>
const filter = document.getElementById('filter');
filter.addEventListener('input', () => {{
  const q = filter.value.trim().toLowerCase();
  for (const row of document.getElementById('rows').children) {{
    const hit = !q || row.dataset.name.includes(q) || row.dataset.desc.includes(q)
                   || row.dataset.author.includes(q);
    row.style.display = hit ? '' : 'none';
  }}
}});
</script>"""
    (out / "index.html").write_text(page("rustyfi packages", body), encoding="utf-8")

    pkg_pages = out / "package"
    pkg_pages.mkdir(parents=True, exist_ok=True)
    for name, pkg in sorted(packages.items()):
        version_rows = []
        for version in sorted(pkg.releases, key=version_key, reverse=True):
            release = pkg.releases[version]
            digest = ""
            if release.sha256:
                digest = f"sha256 <code>{html.escape(release.sha256)}</code>"
            elif release.sha512:
                digest = f"sha512 <code>{html.escape(release.sha512[:32])}…</code>"
            version_rows.append(
                f'<tr><td class="v">{html.escape(version)}</td>'
                f'<td><a href="{html.escape(release.tarball_url)}">tarball</a><br>{digest}</td>'
                f'<td class="v"><span class="tag">{html.escape(release.source_id)}</span></td></tr>'
            )
        # No line at all when upstream declared no `authors:` — see
        # `opam_authors` for why the maintainer is not shown here instead.
        byline = ""
        if pkg.author:
            byline = f'<p class="byline">Author: {html.escape(pkg.author)}</p>'

        # Everything upstream declared about the package. Each row is omitted
        # entirely when it declared nothing: an empty "Licence" row would read
        # as "this package has no licence", which is a different claim from
        # "upstream did not say".
        def link_row(label: str, url: str | None) -> str:
            if not url:
                return ""
            safe = html.escape(url)
            return f'<dt>{label}</dt><dd><a href="{safe}">{safe}</a></dd>'

        rows = ""
        if pkg.license:
            rows += f"<dt>Licence</dt><dd>{html.escape(pkg.license)}</dd>"
        rows += link_row("Homepage", pkg.homepage)
        rows += link_row("Bug tracker", pkg.bug_reports)
        # `dev-repo:` is a VCS url (`git+https://…`), not a page to click, so it
        # is shown as text with its scheme prefix intact.
        if pkg.dev_repo:
            rows += f"<dt>Source</dt><dd><code>{html.escape(pkg.dev_repo)}</code></dd>"
        if pkg.opam_package and pkg.opam_package != name:
            rows += (
                f"<dt>OPAM package</dt><dd><code>{html.escape(pkg.opam_package)}</code>"
                f" — installed here as <code>{html.escape(name)}</code></dd>"
            )
        # Satyrographos publishes a manual as a SEPARATE `<name>-doc` package
        # that builds the PDF at install time, so a reader looking for the
        # documentation finds only the library unless the pair is linked. Both
        # directions, because either page can be the one you landed on.
        doc_name = f"{name}-doc"
        if doc_name in packages:
            rows += (
                f'<dt>Documentation</dt><dd><a href="{html.escape(doc_name)}.html">'
                f"{html.escape(doc_name)}</a> — installing it builds the manual</dd>"
            )
        if name.endswith("-doc") and name[: -len("-doc")] in packages:
            base = name[: -len("-doc")]
            rows += (
                f'<dt>Documents</dt><dd><a href="{html.escape(base)}.html">'
                f"{html.escape(base)}</a></dd>"
            )
        if pkg.rendered_doc:
            rows += (
                f'<dt>Rendered manual</dt><dd><a href="{html.escape(pkg.rendered_doc)}">'
                "PDF, as published upstream</a></dd>"
            )
        home = f'<dl class="meta">{rows}</dl>' if rows else ""
        extra = ""
        body = f"""<p><a href="../index.html">&larr; all packages</a></p>
<h1>{html.escape(name)}</h1>
<p class="lede">{html.escape(pkg.description or "No description.")}</p>
{byline}{home}{extra}
<pre><code>rustyfi install {html.escape(name)}</code></pre>
<h2>Versions</h2>
<div class="wrap"><table><thead><tr><th>Version</th><th>Source archive</th><th>From</th></tr></thead>
<tbody>{''.join(version_rows)}</tbody></table></div>
<footer>Index entry:
<a href="../packages/{html.escape(name)}.toml">packages/{html.escape(name)}.toml</a></footer>"""
        (pkg_pages / f"{name}.html").write_text(
            page(f"{name} — rustyfi packages", body, depth=1), encoding="utf-8"
        )


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def read_fetch_status(work: Path) -> dict[str, dict]:
    path = work / "fetch-status.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return {entry["id"]: entry for entry in data.get("sources", [])}


def clear_output_dir(out: Path) -> None:
    """Empty `<out>`, refusing anything that does not look like our own output.

    `build` is normally pointed at a scratch directory, but a mistyped
    `--out .` would otherwise delete the working tree it was run from.
    """
    if not out.exists():
        return
    if not out.is_dir():
        raise SystemExit(f"--out {out} exists and is not a directory")
    entries = list(out.iterdir())
    ours = {"packages", "package", "index.html", "index.json", "index.toml",
            "build-info.json", "style.css", ".nojekyll"}
    if entries and not any(e.name in ours for e in entries):
        raise SystemExit(
            f"--out {out} is not empty and holds no previously generated index; "
            "refusing to delete it"
        )
    shutil.rmtree(out)


def collect(sources: list[Source], work: Path, log) -> list[SourceResult]:
    """Read every source's checkout into a `SourceResult` — no network, no writes."""
    status = read_fetch_status(work)
    results: list[SourceResult] = []
    for src in sources:
        root = work / src.id
        fetched = status.get(src.id)
        if fetched is not None and not fetched.get("ok", False):
            result = SourceResult(
                source=src, available=False, detail=fetched.get("detail", "fetch failed")
            )
        elif not root.is_dir():
            result = SourceResult(
                source=src, available=False, detail=f"not fetched ({root} is missing)"
            )
        elif src.kind == "opam":
            result = read_opam_source(src, root, log)
        else:
            result = read_native_source(src, root, log)
        if fetched is not None:
            result.commit = fetched.get("commit")
        if not result.available:
            level = "ERROR" if src.required else "SKIP"
            log(f"build  {src.id}: {level} - {result.detail}")
        for skipped in result.skipped:
            log(f"build  {src.id}: skipped {skipped}")
        results.append(result)
    return results


# ---------------------------------------------------------------------------
# the rendered manual
# ---------------------------------------------------------------------------

# PDFs that are not the manual. `__test__/__pdf_snapshots__/…` is a real
# example from `satysfi-base` and `satysfi-arrows`: presenting a regression
# snapshot as "the rendered manual" would be worse than presenting nothing, so
# these are excluded before anything is ranked.
_NOT_A_MANUAL = re.compile(
    r"(^|/)(__test__|__pdf_snapshots__|tests?|snapshots?|examples?)(/|$)", re.I
)


def github_slug(url: str | None) -> str | None:
    """`owner/repo` from a GitHub URL, or None for anything else."""
    if not url or "github.com/" not in url:
        return None
    parts = [p for p in url.split("github.com/", 1)[1].split("/") if p]
    if len(parts) < 2:
        return None
    return f"{parts[0]}/{parts[1].removesuffix('.git')}"


def release_tag(tarball_url: str) -> str | None:
    """The git tag a GitHub archive URL names.

    Both shapes occur in this corpus: `/archive/v1.2.3.tar.gz` and
    `/archive/refs/tags/v1.2.3.tar.gz`.
    """
    if "/archive/" not in tarball_url:
        return None
    tail = tarball_url.split("/archive/", 1)[1].removeprefix("refs/tags/")
    for ext in (".tar.gz", ".tgz", ".zip"):
        if tail.endswith(ext):
            return tail[: -len(ext)]
    return None


def pick_manual(paths: list[str], name: str) -> str | None:
    """The most manual-like PDF among `paths`, or None if none qualifies."""
    cands = [
        p for p in paths if p.lower().endswith(".pdf") and not _NOT_A_MANUAL.search(p)
    ]
    if not cands:
        return None

    def score(path: str) -> tuple:
        low = path.lower()
        stem = low.rsplit("/", 1)[-1][: -len(".pdf")]
        return (
            0 if low.startswith(("doc/", "docs/")) else 1,
            0 if stem in (name, f"{name}-doc", "manual", "main") else 1,
            path.count("/"),
            len(path),
        )

    return sorted(cands, key=score)[0]


def github_tree(slug: str, tag: str, token: str, log) -> list[str] | None:
    api = (
        f"https://api.github.com/repos/{slug}/git/trees/"
        f"{urllib.parse.quote(tag, safe='')}?recursive=1"
    )
    req = urllib.request.Request(
        api,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "rustyfi-packages",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as fh:
            data = json.loads(fh.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        log(f"docs   {slug}@{tag}: {exc}")
        return None
    return [e.get("path", "") for e in data.get("tree", []) or []]


def discover_rendered_docs(packages: dict, work: Path, log) -> None:
    """Fill in `Package.rendered_doc` by looking for a manual in each upstream
    repository, at the tag the newest published version names.

    Best effort, and deliberately so: it needs a token and a network, it is not
    what this index is for, and a package without a link simply shows none. The
    result is cached in `<work>/rendered-docs.json` keyed by `name@tag`, so a
    rebuild re-probes only packages that have released since.
    """
    cache_path = work / "rendered-docs.json"
    cache: dict[str, str | None] = {}
    if cache_path.is_file():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cache = {}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    trees: dict[str, list[str] | None] = {}
    probed = hits = 0
    for name, pkg in sorted(packages.items()):
        latest = pkg.latest()
        slug = github_slug(pkg.homepage)
        tag = release_tag(latest.tarball_url) if latest else None
        if not slug or not tag:
            continue
        key = f"{name}@{tag}"
        if key in cache:
            pkg.rendered_doc = cache[key]
            hits += 1 if cache[key] else 0
            continue
        if not token:
            continue
        # One API call per (repo, tag), not per package: `xpath` and `xpath-gr`
        # ship from the same archive.
        tree_key = f"{slug}@{tag}"
        if tree_key not in trees:
            trees[tree_key] = github_tree(slug, tag, token, log)
            probed += 1
        paths = trees[tree_key]
        found = pick_manual(paths, name) if paths else None
        url = f"https://github.com/{slug}/blob/{tag}/{found}" if found else None
        cache[key] = url
        pkg.rendered_doc = url
        hits += 1 if url else 0
    if not token and not cache:
        log("docs   no GITHUB_TOKEN and no cache; rendered-manual links skipped")
    else:
        log(f"docs   {hits} manual link(s), {probed} repository listing(s) fetched")
    work.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")


def cmd_build(args, log) -> int:
    sources = load_sources(Path(args.config), parse_url_overrides(args.source_url))
    if args.only:
        sources = [s for s in sources if s.id in args.only]
    work = Path(args.work)
    out = Path(args.out)

    results = collect(sources, work, log)

    missing_required = [r.source.id for r in results if not r.available and r.source.required]
    if missing_required and not args.allow_missing:
        log(
            "build: refusing to publish without required source(s) "
            f"{', '.join(missing_required)} - pass --allow-missing to override"
        )
        return 1

    packages = merge(results, log)
    if not getattr(args, "no_doc_links", False):
        discover_rendered_docs(packages, work, log)
    if not packages and not args.allow_empty:
        log("build: refusing to publish an empty index - pass --allow-empty to override")
        return 1

    clear_output_dir(out)
    out.mkdir(parents=True)
    meta = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base_url": args.base_url.rstrip("/"),
    }
    write_package_files(packages, out)
    write_listing(packages, out, meta)
    write_site(packages, results, out, meta)
    (out / "build-info.json").write_text(
        json.dumps(
            {
                "generated_at": meta["generated_at"],
                "base_url": meta["base_url"],
                "package_count": len(packages),
                "sources": [
                    {
                        "id": r.source.id,
                        "url": r.source.url,
                        "kind": r.source.kind,
                        "priority": r.source.priority,
                        "required": r.source.required,
                        "available": r.available,
                        "detail": r.detail,
                        "commit": r.commit,
                        "package_count": len(r.packages),
                        "skipped": r.skipped,
                    }
                    for r in results
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    log(f"build: {len(packages)} package(s) -> {out}")
    for r in results:
        log(f"build: source {r.source.id} contributed {len(r.packages)} package(s)")
    return 0


# ---------------------------------------------------------------------------
# selftest: `build` against the checked-in fixtures, plus synthetic edge cases
# ---------------------------------------------------------------------------


class Checks:
    def __init__(self, verbose: bool):
        self.failures: list[str] = []
        self.count = 0
        self.verbose = verbose

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        self.count += 1
        if condition:
            if self.verbose:
                print(f"  ok    {label}")
        else:
            self.failures.append(f"{label}{': ' + detail if detail else ''}")
            print(f"  FAIL  {label}{': ' + detail if detail else ''}")

    def equal(self, label: str, actual, expected) -> None:
        self.check(label, actual == expected, f"expected {expected!r}, got {actual!r}")


def build_into(here: Path, work: Path, out: Path, log, only: list[str] | None = None) -> int:
    """Run `cmd_build` with selftest defaults — one place that knows the flags."""
    args = argparse.Namespace(
        config=str(here / "sources.toml"),
        work=str(work),
        out=str(out),
        base_url="https://yasuo-ozu.github.io/rustyfi-packages",
        allow_missing=False,
        allow_empty=False,
        source_url=None,
        only=only,
        no_doc_links=True,
    )
    return cmd_build(args, log)


def cmd_selftest(args, log) -> int:
    here = Path(__file__).resolve().parent.parent
    quiet_log = log if args.verbose else (lambda _msg: None)
    c = Checks(args.verbose)

    with tempfile.TemporaryDirectory(prefix="rustyfi-index-selftest-") as tmp:
        tmpdir = Path(tmp)

        # --- 1. the checked-in fixtures, which are trimmed copies of the real
        # Satyrographos entries, plus a small native repository ------------
        out = tmpdir / "out"
        print("fixtures/ -> packages/")
        rc = build_into(here, here / "fixtures", out, quiet_log)
        c.equal("build exits 0", rc, 0)

        pkgs = out / "packages"
        names = sorted(p.stem for p in pkgs.glob("*.toml"))
        c.equal(
            "emitted package set",
            names,
            ["dist", "easytable", "easytable-doc", "hello-rustyfi", "xpath"],
        )
        # The whole point of `strip_prefix`: a user types the library name.
        c.check("opam id is inverted", not (pkgs / "satysfi-xpath.toml").exists())
        c.check("non-satysfi- opam ids are dropped", not (pkgs / "conf-yarn.toml").exists())

        xpath = tomllib.loads((pkgs / "xpath.toml").read_text(encoding="utf-8"))
        c.equal("xpath versions", sorted(xpath["versions"]), ["0.2.0", "0.3.0"])
        c.equal(
            "xpath 0.3.0 tarball",
            xpath["versions"]["0.3.0"]["tarball_url"],
            "https://github.com/yasuo-ozu/satysfi-xpath/archive/v0.3.0.tar.gz",
        )
        c.check(
            "xpath 0.3.0 carries the opam sha512",
            len(xpath["versions"]["0.3.0"].get("sha512", "")) == 128,
        )
        c.check(
            "an opam entry publishes no sha256 it does not have",
            "sha256" not in xpath["versions"]["0.3.0"],
        )
        # Precedence at PACKAGE level: the description is the winning source's.
        c.equal(
            "xpath description comes from the winning source",
            xpath["description"],
            "Advanced path algorithms in SATySFi (rustyfi-repo build)",
        )
        # …but a field only the loser has is still filled in, which is how the
        # generated page can say which opam id a library is published under.
        c.equal("the opam id survives the merge", xpath["opam-package"], "satysfi-xpath")
        # The author takes that same fill-from-the-loser path. Asserting the
        # winning fixture declares none keeps this from passing vacuously if
        # someone adds one to it later.
        winning_xpath = (
            here
            / "fixtures"
            / "rustyfi-repo"
            / "packages"
            / "satysfi-xpath"
            / "satysfi-xpath.0.2.0"
            / "opam"
        ).read_text(encoding="utf-8")
        c.check(
            "the winning xpath entry declares no author",
            opam_authors(winning_xpath) is None,
        )
        c.equal(
            "the author is filled in from the losing source",
            xpath["author"],
            "Yasuo Ozu <yasuo@ozu.email>",
        )

        # Precedence at VERSION level: both sources publish xpath 0.2.0, and
        # `rustyfi-repo` has the lower `priority` number, so its entry wins.
        c.equal("xpath 0.2.0 source", xpath["versions"]["0.2.0"]["source"], "rustyfi-repo")
        c.equal("xpath 0.3.0 source", xpath["versions"]["0.3.0"]["source"], "satyrographos")
        c.check(
            "the lower-precedence 0.2.0 tarball is gone",
            "satysfi-xpath/archive/v0.2.0" not in xpath["versions"]["0.2.0"]["tarball_url"],
        )

        # `satysfi-dist` is the shape that catches a lazy opam reader: 0.0.3 has
        # no `url` block at all and 0.0.11 has `url { git: … }`, neither of
        # which a client can download.
        dist = tomllib.loads((pkgs / "dist.toml").read_text(encoding="utf-8"))
        c.equal("dist keeps only downloadable versions", sorted(dist["versions"]), ["0.0.7"])
        # The two shapes opam writes `authors:` in, both real in this
        # repository: dist's spans lines inside brackets, easytable's is a bare
        # string on the field's own line.
        c.equal("a bracketed authors: list is read", dist["author"], "gfngfn")

        easytable = tomllib.loads((pkgs / "easytable.toml").read_text(encoding="utf-8"))
        c.equal("easytable versions", sorted(easytable["versions"]), ["1.0.0", "1.1.2"])
        c.equal(
            "a bare-string authors: is read",
            easytable["author"],
            "Shinichi Mogami <mogassy@yahoo.co.jp>",
        )

        hello = tomllib.loads((pkgs / "hello-rustyfi.toml").read_text(encoding="utf-8"))
        # A cost, asserted rather than left implicit: rustyfi's own repository
        # now uses Satyrographos' opam layout, and opam's `depends:` grammar
        # (`&`/`|`, filters) is deliberately not translated — so a dependency
        # the fixture DOES declare reaches a client as a leaf. The fixture
        # declares one precisely so this cannot regress unnoticed in either
        # direction: if the reader ever learns to translate them, this fails
        # and someone updates the README that documents the loss.
        c.check(
            "opam `depends:` does not reach the published entry",
            "dependencies" not in hello["versions"]["0.1.0"],
        )
        c.check(
            "…and the fixture really does declare one, so that is not vacuous",
            "satysfi-xpath"
            in (
                here
                / "fixtures"
                / "rustyfi-repo"
                / "packages"
                / "satysfi-hello-rustyfi"
                / "satysfi-hello-rustyfi.0.1.0"
                / "opam"
            ).read_text(encoding="utf-8"),
        )
        c.equal(
            "the entry's own author is published",
            hello["author"],
            "Yasuo Ozu <yasuo@ozu.email>",
        )

        # Every emitted entry must satisfy the reader's own required shape:
        # a `tarball_url` plus at least one digest it knows how to verify.
        for path in sorted(pkgs.glob("*.toml")):
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            for version, entry in data.get("versions", {}).items():
                c.check(
                    f"{path.name} {version} has a tarball_url",
                    bool(entry.get("tarball_url")),
                )
                c.check(
                    f"{path.name} {version} has a verifiable digest",
                    bool(entry.get("sha256") or entry.get("sha512")),
                )

        info = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
        c.equal("build-info counts the packages", info["package_count"], 5)
        listing = json.loads((out / "index.json").read_text(encoding="utf-8"))
        c.equal("index.json lists the same packages", len(listing["packages"]), 5)
        c.check(
            "the latest version is natural-ordered, not lexical",
            [p["version"] for p in listing["packages"] if p["name"] == "easytable"] == ["1.1.2"],
        )
        c.equal(
            "index.json carries the author",
            [p["author"] for p in listing["packages"] if p["name"] == "easytable"],
            ["Shinichi Mogami <mogassy@yahoo.co.jp>"],
        )
        c.check("site pages exist", (out / "index.html").is_file() and (out / "package" / "xpath.html").is_file())

        # The author has to reach the readable half too, escaped: every real
        # one in this repository carries an `<email>`.
        easytable_html = (out / "package" / "easytable.html").read_text(encoding="utf-8")
        c.check(
            "the package page shows the author, escaped",
            "Author: Shinichi Mogami &lt;mogassy@yahoo.co.jp&gt;" in easytable_html,
        )
        # The metadata upstream declared, each shown only when declared.
        c.check("the page shows the licence", "<dt>Licence</dt><dd>MIT</dd>" in easytable_html)
        c.check(
            "the page links the bug tracker",
            "https://github.com/monaqa/satysfi-easytable/issues" in easytable_html,
        )
        c.check(
            "the page shows the dev-repo as text, not a link",
            "<dd><code>git+https://github.com/monaqa/satysfi-easytable.git</code></dd>"
            in easytable_html,
        )
        # The `<name>` / `<name>-doc` pairing, both directions.
        c.check(
            "a library links its documentation package",
            'href="easytable-doc.html"' in easytable_html,
        )
        doc_html = (out / "package" / "easytable-doc.html").read_text(encoding="utf-8")
        c.check("a doc package links back to its library", 'href="easytable.html"' in doc_html)
        # A package that declared none of it must show no empty rows, which
        # would read as "this package has no licence" rather than "upstream did
        # not say".
        # Two different omissions, so neither check can pass for the wrong
        # reason: `hello-rustyfi` declares a licence but no bug tracker, and
        # `dist` declares a bug tracker but no licence.
        hello_html = (out / "package" / "hello-rustyfi.html").read_text(encoding="utf-8")
        c.check(
            "an undeclared bug tracker shows no row",
            "<dt>Bug tracker</dt>" not in hello_html and "<dt>Licence</dt>" in hello_html,
        )
        dist_html = (out / "package" / "dist.html").read_text(encoding="utf-8")
        c.check(
            "an undeclared licence shows no row",
            "<dt>Licence</dt>" not in dist_html and "<dt>Bug tracker</dt>" in dist_html,
        )
        c.check(
            "no rendered-manual link without a lookup",
            "<dt>Rendered manual</dt>" not in easytable_html,
        )
        index_html = (out / "index.html").read_text(encoding="utf-8")
        c.check(
            "the listing has NO Author column (it lives on the package page)",
            "<th>Author</th>" not in index_html,
        )
        c.check(
            "the filter box can match an author",
            'data-author="gfngfn"' in index_html and "dataset.author" in index_html,
        )

        # --- 2. version ordering, which decides what the site calls "latest" --
        c.check("0.0.11 sorts above 0.0.7", version_key("0.0.11") > version_key("0.0.7"))
        c.check("a git-describe suffix sorts above its tag", version_key("0.0.11-2-gcc6a054e") > version_key("0.0.11"))
        c.check("a +dev suffix sorts above its release", version_key("0.0.3+dev2019.02.10") > version_key("0.0.3"))

        # --- 3. a source that contributed nothing ---------------------------
        print("a missing source degrades, loudly")
        empty_work = tmpdir / "work-missing"
        solo = empty_work / "rustyfi-repo" / "packages" / "satysfi-solo" / "satysfi-solo.1.0.0"
        solo.mkdir(parents=True)
        (solo / "opam").write_text(
            'opam-version: "2.0"\n'
            'synopsis: "the only package this source has"\n'
            "url {\n"
            '  src: "https://packages.rustyfi.invalid/solo-1.0.0.tar.gz"\n'
            f'  checksum: [ "sha256={"a" * 64}" ]\n'
            "}\n",
            encoding="utf-8",
        )
        out2 = tmpdir / "out-missing"
        rc = build_into(here, empty_work, out2, quiet_log)
        c.equal("a missing REQUIRED source fails the build", rc, 1)
        c.check("nothing was published", not out2.exists())

        rc = build_into(here, empty_work, out2, quiet_log, only=["rustyfi-repo"])
        c.equal("--only drops the required source from the run", rc, 0)
        info2 = json.loads((out2 / "build-info.json").read_text(encoding="utf-8"))
        c.equal("only one source is reported", [s["id"] for s in info2["sources"]], ["rustyfi-repo"])

        # The same run with the required source present but the OPTIONAL one
        # missing must publish, say so in build-info.json, and warn on the page.
        half_work = tmpdir / "work-half"
        half_work.mkdir()
        shutil.copytree(here / "fixtures" / "satyrographos", half_work / "satyrographos")
        out3 = tmpdir / "out-half"
        rc = build_into(here, half_work, out3, quiet_log)
        c.equal("a missing OPTIONAL source still publishes", rc, 0)
        info3 = json.loads((out3 / "build-info.json").read_text(encoding="utf-8"))
        missing = [s for s in info3["sources"] if not s["available"]]
        c.equal("the missing source is named in build-info.json", [s["id"] for s in missing], ["rustyfi-repo"])
        c.check(
            "the page says the index is partial",
            "Partial index" in (out3 / "index.html").read_text(encoding="utf-8"),
        )
        half_xpath = tomllib.loads((out3 / "packages" / "xpath.toml").read_text(encoding="utf-8"))
        c.equal(
            "with rustyfi-repo gone, 0.2.0 falls back to the opam entry",
            half_xpath["versions"]["0.2.0"]["source"],
            "satyrographos",
        )

        # --- 4. entries that must never reach a client ----------------------
        print("malformed and hostile entries are refused")
        bad_work = tmpdir / "work-bad"
        opam_pkgs = bad_work / "satyrographos" / "packages"
        # A package id that does not survive being a file name and a URL path
        # segment. A directory name can hold no `/`, so the reachable hazards
        # are spaces and the like — and the id that is EXACTLY the prefix,
        # which strips to the empty name and would emit `packages/.toml`.
        for hostile in ("satysfi-bad name", "satysfi-"):
            d = opam_pkgs / hostile / f"{hostile}.1.0.0"
            d.mkdir(parents=True)
            (d / "opam").write_text(
                'synopsis: "hostile"\nurl {\n  src: "https://example.invalid/x.tar.gz"\n'
                f'  checksum: [ "sha256={"b" * 64}" ]\n}}\n',
                encoding="utf-8",
            )
        # `maintainer:` but no `authors:` — the shape where a fallback would
        # silently publish the curator as the author. It must emit nothing.
        good = opam_pkgs / "satysfi-good" / "satysfi-good.1.0.0"
        good.mkdir(parents=True)
        (good / "opam").write_text(
            'synopsis: "fine"\nmaintainer: "A Curator <curator@example.invalid>"\n'
            'url {\n  src: "https://example.invalid/good.tar.gz"\n'
            f'  checksum: [ "sha512={"c" * 128}" ]\n}}\n',
            encoding="utf-8",
        )
        # A version whose only checksum is md5: the client verifies sha256 or
        # sha512, so publishing it would mean publishing an unverifiable entry.
        md5_only = opam_pkgs / "satysfi-good" / "satysfi-good.0.9.0"
        md5_only.mkdir(parents=True)
        (md5_only / "opam").write_text(
            'synopsis: "fine"\nurl {\n  src: "https://example.invalid/old.tar.gz"\n'
            '  checksum: [ "md5=0123456789abcdef0123456789abcdef" ]\n}\n',
            encoding="utf-8",
        )
        # The same two failure shapes, in rustyfi's own repository — which now
        # uses the opam layout, so these are opam-shaped: an entry naming no
        # archive at all, and one whose version directory does not match its
        # package directory (opam keys the release by that directory, so the
        # mismatch files it under a package it does not name).
        own_pkgs = bad_work / "rustyfi-repo" / "packages"
        nourl = own_pkgs / "satysfi-nourl" / "satysfi-nourl.1.0.0"
        nourl.mkdir(parents=True)
        (nourl / "opam").write_text(
            'opam-version: "2.0"\nsynopsis: "names no archive"\n', encoding="utf-8"
        )
        misfiled = own_pkgs / "satysfi-misfiled" / "wrong-name.1.0.0"
        misfiled.mkdir(parents=True)
        (misfiled / "opam").write_text(
            'opam-version: "2.0"\nurl {\n'
            '  src: "https://packages.rustyfi.invalid/m.tar.gz"\n'
            f'  checksum: [ "sha256={"b" * 64}" ]\n'
            "}\n",
            encoding="utf-8",
        )
        out4 = tmpdir / "out-bad"
        rc = build_into(here, bad_work, out4, quiet_log)
        c.equal("the build still succeeds", rc, 0)
        emitted = sorted(p.stem for p in (out4 / "packages").glob("*.toml"))
        c.equal("only the sound entry is published", emitted, ["good"])
        c.check("no empty-named entry was emitted", not (out4 / "packages" / ".toml").exists())
        good_idx = tomllib.loads((out4 / "packages" / "good.toml").read_text(encoding="utf-8"))
        c.equal("the md5-only version is dropped", sorted(good_idx["versions"]), ["1.0.0"])
        c.check("a maintainer is NOT published as the author", "author" not in good_idx)
        c.check(
            "…and the page carries no byline either",
            "Author:" not in (out4 / "package" / "good.html").read_text(encoding="utf-8"),
        )
        info4 = json.loads((out4 / "build-info.json").read_text(encoding="utf-8"))
        skipped = [s for src in info4["sources"] for s in src["skipped"]]
        # Every shape the configured sources can drop, reported. Both sources
        # are opam-shaped now, so there is no "not valid TOML" case to expect:
        # rustyfi's own repository moved to Satyrographos' layout.
        for shape in (
            "unsafe package name",
            "no sha256/sha512",
            "no downloadable url block",
            "version directory is not named",
        ):
            c.check(
                f"a drop is reported in build-info.json: {shape}",
                any(shape in s for s in skipped),
                f"{skipped}",
            )
        # The misfiled entry must not merely be reported — it must not be
        # PUBLISHED. Before this was refused, a version directory that did not
        # name its own package was published at an invented version (the whole
        # directory name), which a client would then be asked to pin.
        c.check(
            "a misfiled version directory publishes nothing",
            not (out4 / "packages" / "misfiled.toml").exists(),
        )

        # --- 5. what an unreachable remote is REPORTED as -------------------
        # `fetch` itself needs a network; the reporting does not, and the
        # reporting is where a useless message hides a real outage.
        not_found = subprocess.CompletedProcess(
            args=[], returncode=128,
            stdout="",
            stderr="ERROR: Repository not found.\nfatal: Could not read from remote repository.\n"
                   "\nPlease make sure you have the correct access rights\n"
                   "and the repository exists.\n",
        )
        c.equal(
            "a clone failure is reported by its diagnosis, not its last line",
            git_failure_detail(not_found),
            "ERROR: Repository not found.",
        )

        # --- 6. quoting, the realistic way to emit unparseable TOML ---------
        pkg = Package(
            name="q",
            description='a "quoted" \\ description\nsecond line',
            author='O\'Brien, "Bob" <b@example.invalid>',
        )
        pkg.releases["1.0"] = Release(
            version="1.0", tarball_url="https://example.invalid/q.tar.gz",
            sha256="d" * 64, sha512=None, source_id="t",
        )
        reparsed = tomllib.loads(package_toml(pkg))
        c.equal("a hostile description round-trips", reparsed["description"], pkg.description)
        c.equal("a hostile author round-trips", reparsed["author"], pkg.author)

        # --- 7. the `authors:` reader itself --------------------------------
        print("authors: is read in both of opam's shapes")
        c.equal(
            "a bare string",
            opam_authors('authors: "Ada Lovelace"\nhomepage: "https://example.invalid"\n'),
            "Ada Lovelace",
        )
        c.equal(
            "a list spanning lines, joined",
            opam_authors('authors: [\n  "Ada"\n  "Grace"\n]\nlicense: "MIT"\n'),
            "Ada, Grace",
        )
        c.equal("a list on one line", opam_authors('authors: [ "Ada" "Grace" ]\n'), "Ada, Grace")

        # --- the rendered-manual lookup, as pure functions -------------------
        print("finding a package's rendered manual")
        c.equal("a slug from an https url", github_slug("https://github.com/monaqa/x"), "monaqa/x")
        c.equal("a .git suffix is dropped", github_slug("https://github.com/a/b.git"), "a/b")
        c.equal("a deep url still yields the repo", github_slug("https://github.com/a/b/tree/v1"), "a/b")
        c.equal("a non-GitHub homepage has no slug", github_slug("https://example.org/x"), None)
        c.equal("no homepage at all", github_slug(None), None)

        c.equal("a plain archive tag", release_tag("https://x/archive/v1.2.3.tar.gz"), "v1.2.3")
        c.equal(
            "the refs/tags form",
            release_tag("https://x/archive/refs/tags/v0.1.0.tar.gz"),
            "v0.1.0",
        )
        c.equal("a tag with no v prefix", release_tag("https://x/archive/1.0.0.tar.gz"), "1.0.0")
        c.equal("not an archive url", release_tag("https://x/releases/download/a.tar.gz"), None)

        # The failure that matters: `satysfi-base` and `satysfi-arrows` commit
        # regression-test PDFs, and presenting one as "the rendered manual"
        # would be worse than presenting nothing.
        c.equal(
            "a test snapshot is never taken for a manual",
            pick_manual(["__test__/__pdf_snapshots__/regression-1.pdf"], "base"),
            None,
        )
        c.equal(
            "the doc/ manual wins over anything else",
            pick_manual(["misc/old.pdf", "doc/manual.pdf"], "algorithm"),
            "doc/manual.pdf",
        )
        c.equal(
            "a manual named after the package wins",
            pick_manual(["doc/other.pdf", "doc/azmath.pdf"], "azmath"),
            "doc/azmath.pdf",
        )
        c.equal("no PDFs at all", pick_manual(["src/x.satyh", "README.md"], "x"), None)
        c.equal(
            "a snapshot is skipped even when it is the only PDF under doc/",
            pick_manual(["doc/tests/snap.pdf"], "x"),
            None,
        )
        c.equal("no authors: field at all", opam_authors('synopsis: "x"\n'), None)
        c.equal("an empty list", opam_authors("authors: [\n]\n"), None)
        # A bracket inside a name would end a naive scan mid-list, dropping
        # every author after it.
        c.equal(
            "a bracket inside a name does not close the list",
            opam_authors('authors: [ "Ada [the] Countess" "Grace" ]\n'),
            "Ada [the] Countess, Grace",
        )
        # Only column zero is a field: opam nests `authors:`-shaped keys inside
        # `url { … }` and `extra-source "…" { … }` blocks.
        c.equal(
            "an indented occurrence is not a top-level field",
            opam_field_values('url {\n  authors: "Nested"\n}\n', "authors:"),
            [],
        )

    print()
    if c.failures:
        print(f"selftest: {len(c.failures)} of {c.count} checks FAILED")
        for f in c.failures:
            print(f"  - {f}")
        return 1
    print(f"selftest: all {c.count} checks passed")
    return 0


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config", default=str(here / "sources.toml"), help="sources.toml to read"
    )
    parser.add_argument(
        "--work", default=str(here / "work"), help="directory holding one checkout per source"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_shared(p):
        p.add_argument(
            "--source-url",
            action="append",
            metavar="ID=URL",
            help="override a source's url (repeatable); an empty URL is ignored",
        )
        p.add_argument("--only", action="append", help="restrict the run to this source id (repeatable)")

    fetch = sub.add_parser("fetch", help="clone every source (the only networked step)")
    add_shared(fetch)
    fetch.set_defaults(func=cmd_fetch)

    build = sub.add_parser("build", help="transform the fetched checkouts into a publishable site")
    add_shared(build)
    build.add_argument("--out", default=str(here / "out"), help="site output directory")
    build.add_argument(
        "--base-url",
        default="https://yasuo-ozu.github.io/rustyfi-packages",
        help="public URL of the published index, shown in the generated docs",
    )
    build.add_argument(
        "--allow-missing", action="store_true", help="publish even if a required source is missing"
    )
    build.add_argument(
        "--no-doc-links",
        action="store_true",
        help="skip the GitHub lookup for each package's rendered manual",
    )
    build.add_argument(
        "--allow-empty", action="store_true", help="publish even if no package survived"
    )
    build.set_defaults(func=cmd_build)

    selftest = sub.add_parser(
        "selftest", help="build the checked-in fixtures and assert the result (no network)"
    )
    selftest.add_argument("-v", "--verbose", action="store_true", help="print every check and log line")
    selftest.set_defaults(func=cmd_selftest)

    args = parser.parse_args(argv)

    def log(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    return args.func(args, log)


if __name__ == "__main__":
    sys.exit(main())
