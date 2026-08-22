# rustyfi-packages

A static package index for [rustyfi](https://github.com/yasuo-ozu/rustyfi),
regenerated from its upstream repositories on a cron and published to GitHub
Pages at <https://yasuo-ozu.github.io/rustyfi-packages>.

The site is not a catalogue with an index next to it — the site **is** the
index. Every page a person reads is generated from the same data the machine
half serves, so the two cannot drift.

This repository holds only inputs: the generator, `sources.toml`, and the
fixtures the generator is tested against. Nothing generated is ever committed;
the workflow uploads `out/` as a Pages artifact and deploys that.

## Using it

Add to `~/.config/rustyfi/config.toml`:

```toml
[[registry]]
url = "https://yasuo-ozu.github.io/rustyfi-packages"
kind = "sparse"
```

then

```console
$ rustyfi install xpath
```

`kind = "sparse"` is the transport a static host serves well: the client GETs
`<url>/packages/<name>.toml` for the one package it needs and nothing else —
no clone, no whole-index download.

Note the one thing sparse cannot do: **`rustyfi search` cannot enumerate a
sparse index.** There is no listing endpoint in the format, so the client
refuses rather than guessing. Use the filter box on the site, or read
[`index.json`](https://yasuo-ozu.github.io/rustyfi-packages/index.json). A
`search`-capable setup needs a git or plain-directory index instead
(`kind = "git"`), which is what rustyfi's shipped default `config.toml`
configures against Satyrographos' own repository.

### Names

The index is keyed by **the name you type**. Satyrographos publishes the
library `xpath` as the opam package `satysfi-xpath`; here it is
`packages/xpath.toml`, and `rustyfi install satysfi-xpath` is deliberately not
found. Each entry records the opam id it came from (`opam-package`) so the
provenance stays visible.

## What gets published

```
/                      index.html      the readable catalogue + filter box
                       index.json      the whole-index listing (name, latest, author, versions, sources)
                       index.toml      the same listing, TOML
                       build-info.json what each source contributed, and what it skipped and why
                       style.css
/packages/<name>.toml                  THE index; one GET per package for a sparse client
/package/<name>.html                   the readable page for one package
```

A `packages/<name>.toml`, exactly as `rustyfi-satyrographos`'s `registry.rs`
documents it, plus three keys that reader ignores (`author`, `homepage`, and
`source` on each version, recording which upstream it came from):

```toml
description = "Advanced path algorithms in SATySFi (rustyfi-native build)"
author = "Yasuo Ozu <yasuo@ozu.email>"
homepage = "https://github.com/yasuo-ozu/satysfi-xpath"
opam-package = "satysfi-xpath"

[versions."0.2.0"]
tarball_url = "https://packages.rustyfi.invalid/xpath/xpath-0.2.0.tar.gz"
sha256 = "350d31b14ead234675ca2afe536bcd864398e0002ddd22eb37fd69b222526e8d"
source = "rustyfi-repo"

[versions."0.3.0"]
tarball_url = "https://github.com/yasuo-ozu/satysfi-xpath/archive/v0.3.0.tar.gz"
sha512 = "35dd407893db122c985da4547a0252c4e8dc2876f54614efa50d2cefca35652c17f536900e474845089133aff9e8aade791ef21bd2dfa98edcf1b9210bb4e97f"
source = "satyrographos"
```

Every published version carries a `sha256` or a `sha512`, because those are
the two digests the client verifies; a version whose only checksum is md5 is
dropped rather than published as something nothing can check. So is a version
with no downloadable archive at all — `satysfi-dist`'s newer entries carry
`url { git: … }`, a repository to build from rather than a file to fetch.

`author` comes from the opam `authors:` field of the newest installable
version, in either shape the repository writes it — a bare
`authors: "Name <mail>"` and a bracketed list spanning lines, joined with
commas. It is **not** backfilled from `maintainer:` when a package declares no
authors: the two name different roles (`satysfi-dist` is authored by `gfngfn`
and maintained by the repository's curator), and a consumer reading `author`
would have no way to tell which one it got. An absent key means upstream
declared none.

opam's `depends:` is **not** translated. It names dependencies by opam id and
constrains them in a grammar (`&`/`|`, filters) that this index's
`dependencies` table cannot express; guessing would resolve the wrong thing.
`registry.rs` gives the same reasoning for the client-side reader. A
rustyfi-native entry may declare `dependencies` directly, in the solver's own
constraint syntax.

## Sources and precedence

`sources.toml` declares them. Today:

| id | kind | wins ties | required |
|---|---|---|---|
| `rustyfi-repo` | native (`packages/<name>.toml`) | yes (`priority = 10`) | no |
| `satyrographos` | opam (`packages/<id>/<id>.<v>/opam`) | no (`priority = 20`) | yes |

The precedence rule, in full:

1. Sources are sorted **once**, by `(priority, id)`, before anything is read.
   Nothing downstream can resolve a collision by directory-walk or dict order,
   and two sources can never tie.
2. The first source to publish a given **(package, version)** owns that
   version. Later sources still contribute versions the winner does not have,
   so a native repository pinning one build does not hide the ten releases
   Satyrographos has for the same name. Each `[versions."v"]` records its
   `source`, so a mixed entry stays auditable.
3. Package-level metadata (`description`, `author`, `homepage`) is the
   winner's; a field only a loser has (`opam-package`, and in practice
   `author`, which no native entry has to repeat) is still filled in.

`rustyfi-repo` wins because it is rustyfi's own curated entry: it can pin a
rustyfi-ready archive and declare real dependencies, neither of which survives
the opam translation. It does not exist yet — `sources.toml` carries an empty
url, the run reports it unavailable, and the Satyrographos half publishes
alone. Point it somewhere with the workflow's `native_repo_url` input, or
locally with `--source-url rustyfi-repo=https://…`.

### When a source is unreachable

A **required** source that will not clone fails the run: publishing an index
missing every package it carries would look like those packages were
withdrawn. An **optional** one is skipped, named with its reason in
`build-info.json` and in the build log, and flagged as a *Partial index*
banner on the generated page. A half-index is never published silently.
`--allow-missing` overrides the first case deliberately (the workflow exposes
it as a dispatch input).

## Running it locally

Python 3.11+ (`tomllib`), standard library only. This repository is
independent of the rustyfi workspace and does not build or link any of it.

```console
$ python3 tools/rustyfi_index.py selftest          # offline: build fixtures/ and assert
$ python3 tools/rustyfi_index.py fetch             # the ONLY networked step
$ python3 tools/rustyfi_index.py build             # pure transform -> out/
$ python3 tools/rustyfi_index.py --work fixtures build --out /tmp/site
```

`fetch` clones each source into `work/<id>/` and records the outcome in
`work/fetch-status.json`; `build` reads `work/` and writes `out/`, never
opening a socket. `fixtures/` is laid out exactly like a `work/` directory,
which is what makes the whole transform testable offline.

### Checking it against a real rustyfi

`selftest` checks what the index says. `roundtrip.py` checks that rustyfi's
own reader agrees — it serves a generated index on loopback the way Pages
serves it, points a sparse `config.toml` at it, and runs the binary:

```console
$ RUSTYFI_BIN=/path/to/rustyfi python3 tools/roundtrip.py
rustyfi: /path/to/rustyfi
1. install the library name
  ok    `rustyfi install xpath` succeeds
  ok    the sparse GET was for packages/xpath.toml
  ok    files were materialised under dist/
  ok    the version installed is the opam entry's newest
2. the opam id is NOT the key
  ok    `rustyfi install satysfi-xpath` is not found
  ok    …and it really did ask for packages/satysfi-xpath.toml
3. resolution reaches the published tarball_url
  ok    `rustyfi install xpath@0.2.0` fails fetching exactly what we published

roundtrip: all checks passed
```

Step 1 downloads a real archive; `--no-network` runs steps 2 and 3 only.

## Fixtures

`fixtures/satyrographos/` holds eight real, unmodified `opam` files, trimmed
to the versions that make a point:

- `satysfi-xpath` 0.2.0 + 0.3.0 — the name inversion, and the collision the
  native repository resolves.
- `satysfi-easytable` 1.0.0 + 1.1.2 — an ordinary package.
- `satysfi-dist` 0.0.3 (no `url` block), 0.0.7 (sha512 only, publishable),
  0.0.11 (`url { git: … }`) — the three shapes an opam entry's source can
  take, only one of which a client can install.
- `conf-yarn` 0.1 — not a `satysfi-` package, so it must not appear at all.

`fixtures/rustyfi-repo/` holds two hand-written native entries. Their archive
URLs are under `.invalid` on purpose: nothing offline fetches them, and a
copy-paste into a real index fails loudly instead of resolving somewhere.

## The workflow

`.github/workflows/pages.yml` — daily at 04:17 UTC plus `workflow_dispatch`.
It runs the selftest, fetches, builds with `--base-url` taken from
`actions/configure-pages` (so the page tells users the URL Pages actually
serves), uploads `out/` and deploys it with `actions/deploy-pages`. Nothing is
committed back. Every action is pinned to a commit sha, not a tag: a tag is
mutable and this job runs unattended with `pages: write`.
