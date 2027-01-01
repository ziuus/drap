# DRAP Linux distribution candidate (not a release)

The reviewed `main` source at `7def525883481e63a8deefb36317b28b5f1287a8` has a tag-triggered packaging workflow that recursively copies `bin`, `client`, `certs`, and `docs`, omits the required `share.sh` used by the CLI, hub and installer, and packages historical certificate material by directory name. That workflow remains unchanged and **must not be triggered as a distribution gate**. This helper defines a local candidate layout without recursive copying or certificates.

The candidate is for the current Python/Linux route (`run.sh`, `server.py`, `hub.py`, `overlay.py`, `localsend_service.py`, `share.sh`, the documented installer and two CLI files), with the explicitly listed client HTML/JS/CSS/service worker, manifest and icons. The two named README still illustrations and three named sample stills used by the Python route are listed individually. The nested `drap/` structure is preserved. The actual ownership/rights and appearance of those stills are not tested by the fixture suite. The alternate TypeScript and Android routes, generated QR, arbitrary `docs`, user transfer/download state, certificates/keys, demo videos, and any unexpected source/build files are excluded. Demo video fallbacks are consequently not included; the current README/runtime needs route-specific review before public distribution.

## Prepare a local candidate only after a verified fresh build

An authorized build job must independently verify its source commit and produce a **fresh** Linux x86-64 `drap-overlay` into a separate build staging directory. Do not use an old executable found under `bin/` or an earlier release archive. Record the exact produced SHA-256 and source commit from that build. The helper compares those supplied values, validates regular-file mode and a minimal ELF architecture header, and refuses missing or mismatched input. A digest/header check is not proof of compilation, fresh provenance or executable behavior; the build producer owns those prerequisites.

Inspect the offline helper's interface:

```sh
python3 scripts/package_candidate.py --help
```

Pass an absolute `--source-root`, explicit stable `--version` matching the reviewed `package.json`, verified `--source-commit`, separately staged `--overlay`, `--overlay-built-from` and `--overlay-sha256` recorded by that fresh build, and a new existing `--output-dir`. No tag, build, install, package manager, service, network or publishing command is run. The helper refuses symlinks, hardlinks, unexpected file modes and any output overwrite. Existing source files are not changed. A successful local operation writes a deterministic `drap-vX.Y.Z-linux-x86_64.candidate.tar.gz` and matching `.sha256` in the specified output directory. Its `PACKAGE-MANIFEST.json` identifies exactly the included source/overlay paths, modes, byte sizes and digests. `SHA256SUMS` verifies the extracted files; `PACKAGE-NOTES.txt` marks release boundaries. Candidate names deliberately do not match the old auto-update release asset name.

## Actual verification scope

The tests use **entirely fabricated harmless fixture files**, including fake image text, a fabricated non-runnable ELF header and fake excluded key filenames. They do not open real TLS keys, use a historic overlay, copy actual application media, run the installer or exercise LAN/Wayland. They compare two archives byte-for-byte; check the exact member allowlist, path/mode/content/digest consistency; reject missing required inputs, key names, links, mode/architecture and build digest/commit mismatch; and verify an output pair conflict does not replace unrelated files. Run the local helper tests with Python 3.10+:

```sh
python3 -m unittest discover -s tests -p 'test_package_candidate.py' -v
```

**Hold publication:** before a public artifact, complete a real fresh locked native overlay build and supported-device Linux/Wayland installation/recovery test, verify clean dependencies and all included static media, and separately establish safe per-install TLS provisioning and runtime behavior without ever shipping shared private keys. The current server's HTTPS/PWA behavior depends on certificate files; simply omitting them does not make the current runtime ready or secure. Never trigger the existing tag release or distribute this fixture candidate as a product. Only after those prerequisites should a separately reviewed CI change use the allowlisted packaging path and coherent checksum pair.
