#!/usr/bin/env python3
"""Serve a generated index over HTTP and install out of it with a real rustyfi.

The generator's own `selftest` checks what this index SAYS. This checks that
rustyfi's reader AGREES: it builds `fixtures/` into a site, serves it on
loopback exactly the way GitHub Pages serves it, points a `config.toml` at it
with `kind = "sparse"`, and runs the binary.

Three assertions, in order of what they prove:

  1. `rustyfi install xpath` resolves and installs — the opam package
     `satysfi-xpath` really does come out installable under the library name.
  2. `rustyfi install satysfi-xpath` does NOT resolve — the index is keyed by
     the name a user types, not by the opam id. A sparse index has no
     `satysfi-`-prefix fallback (that lives in the local/opam reader), so this
     is a real 404 for a real request.
  3. `rustyfi install xpath@0.2.0` fails naming the exact `tarball_url` this
     index published for 0.2.0 — which proves the per-package GET, the TOML
     parse and the version selection all worked, without downloading anything.

(1) needs the network, because it fetches the archive the real Satyrographos
entry points at; (2) and (3) do not. `--no-network` runs only the latter two.

Standard library only, and no rustyfi crate is linked: the binary is whatever
`$RUSTYFI_BIN`/`PATH` provides.
"""

from __future__ import annotations

import argparse
import http.server
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(HERE / "tools"))
import rustyfi_index  # noqa: E402  (path is set immediately above)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    """`SimpleHTTPRequestHandler` that records requests instead of logging them.

    The record is an assertion, not a convenience: it is how this script knows
    the client really did GET `packages/<name>.toml` rather than finding the
    package some other way.
    """

    requests: list[str] = []

    def log_message(self, fmt, *args):  # noqa: A003 - base-class name
        pass

    def do_GET(self):  # noqa: N802 - base-class name
        QuietHandler.requests.append(self.path)
        super().do_GET()


def serve(root: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    handler = lambda *a, **kw: QuietHandler(*a, directory=str(root), **kw)  # noqa: E731
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def find_rustyfi() -> str | None:
    explicit = os.environ.get("RUSTYFI_BIN")
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return shutil.which("rustyfi")


def run_install(binary: str, spec: str, tmp: Path, base: str, extra_env: dict) -> subprocess.CompletedProcess:
    env = dict(os.environ, **extra_env)
    return subprocess.run(
        [binary, "install", spec, "--dest", str(tmp / "root")],
        # `cwd` matters: `install` looks for a `Satyristes` upward from it and
        # a project's own registry would replace the config's.
        cwd=str(tmp),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--no-network", action="store_true", help="skip the assertion that downloads an archive"
    )
    parser.add_argument(
        "--skip-without-rustyfi",
        action="store_true",
        help="exit 0 (rather than failing) when no rustyfi binary can be found",
    )
    args = parser.parse_args(argv)

    binary = find_rustyfi()
    if binary is None:
        print("no rustyfi binary: set $RUSTYFI_BIN or put `rustyfi` on PATH")
        return 0 if args.skip_without_rustyfi else 1
    print(f"rustyfi: {binary}")

    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"  {'ok   ' if ok else 'FAIL '} {label}")
        if not ok:
            if detail:
                print(f"        {detail}")
            failures.append(label)

    with tempfile.TemporaryDirectory(prefix="rustyfi-roundtrip-") as tmpname:
        tmp = Path(tmpname)
        out = tmp / "site"
        rc = rustyfi_index.build_into(HERE, HERE / "fixtures", out, lambda m: None)
        if rc != 0:
            print("the generator failed; nothing to round-trip")
            return 1

        published = tomllib.loads((out / "packages" / "xpath.toml").read_text(encoding="utf-8"))
        httpd, base = serve(out)
        try:
            config_dir = tmp / "config"
            config_dir.mkdir()
            # Verbatim the stanza the generated site tells a user to write.
            (config_dir / "config.toml").write_text(
                f'[[registry]]\nurl = "{base}"\nkind = "sparse"\n', encoding="utf-8"
            )
            env = {
                "RUSTYFI_CONFIG_DIR": str(config_dir),
                # A warm global archive cache would let a fetch "succeed"
                # without the URL this index published ever being requested.
                "RUSTYFI_ARCHIVE_CACHE": str(tmp / "archives"),
                "RUSTYFI_REGISTRY_CACHE": str(tmp / "regcache"),
            }
            # Anything already exported would override the config file.
            for leak in ("RUSTYFI_REGISTRY", "RUSTYFI_OFFLINE", "RUSTYFI_LIB_ROOT"):
                env[leak] = ""

            if not args.no_network:
                print("1. install the library name")
                proc = run_install(binary, "xpath", tmp, base, env)
                check(
                    "`rustyfi install xpath` succeeds",
                    proc.returncode == 0,
                    (proc.stdout + proc.stderr).strip()[-2000:],
                )
                check(
                    "the sparse GET was for packages/xpath.toml",
                    "/packages/xpath.toml" in QuietHandler.requests,
                    f"requests: {QuietHandler.requests}",
                )
                installed = sorted(
                    p.relative_to(tmp / "root").as_posix()
                    for p in (tmp / "root").rglob("*")
                    if p.is_file()
                )
                check(
                    "files were materialised under dist/",
                    any(p.startswith("dist/") for p in installed),
                    f"{installed[:10]}",
                )
                check(
                    "the version installed is the opam entry's newest",
                    "xpath 0.3.0" in (proc.stdout + proc.stderr),
                    (proc.stdout + proc.stderr).strip()[-500:],
                )
            else:
                print("1. skipped (--no-network)")

            print("2. the opam id is NOT the key")
            proc = run_install(binary, "satysfi-xpath", tmp, base, env)
            check(
                "`rustyfi install satysfi-xpath` is not found",
                proc.returncode != 0 and "not found" in (proc.stdout + proc.stderr),
                (proc.stdout + proc.stderr).strip()[-500:],
            )
            check(
                "…and it really did ask for packages/satysfi-xpath.toml",
                "/packages/satysfi-xpath.toml" in QuietHandler.requests,
                f"requests: {QuietHandler.requests}",
            )

            print("3. resolution reaches the published tarball_url")
            want = published["versions"]["0.2.0"]["tarball_url"]
            proc = run_install(binary, "xpath@0.2.0", tmp, base, env)
            check(
                "`rustyfi install xpath@0.2.0` fails fetching exactly what we published",
                proc.returncode != 0 and want in (proc.stdout + proc.stderr),
                f"wanted {want} in output; got {(proc.stdout + proc.stderr).strip()[-500:]}",
            )
        finally:
            httpd.shutdown()

    print()
    if failures:
        print(f"roundtrip: {len(failures)} check(s) FAILED")
        return 1
    print("roundtrip: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
