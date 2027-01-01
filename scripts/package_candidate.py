"""Prepare a local, non-published DRAP Python-route Linux distribution candidate."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile

# Exact reviewed paths; no recursive copying, generated state, certificates, or demo videos.
FILES = {
    'LICENSE': 0o644, 'README.md': 0o644, 'package.json': 0o644,
    'install.sh': 0o755, 'run.sh': 0o755, 'share.sh': 0o755,
    'server.py': 0o755, 'hub.py': 0o755, 'overlay.py': 0o755,
    'localsend_service.py': 0o644, 'bin/drap.js': 0o755, 'bin/drooop.js': 0o755,
    'client/index.html': 0o644, 'client/style.css': 0o644, 'client/app.js': 0o644,
    'client/manifest.json': 0o644, 'client/sw.js': 0o644,
    'client/icon-192.png': 0o644, 'client/icon-512.png': 0o644,
    # Only explicitly named still illustrations used by the README/Python route.
    'assets/drap_chromatic_ambience.png': 0o644, 'assets/drap_water_ripple.png': 0o644,
    'media/sample_photo1.jpg': 0o644, 'media/sample_photo2.jpg': 0o644, 'media/sample_photo3.jpg': 0o644,
}
OVERLAY_MEMBER = 'bin/drap-overlay'
MAX_FILE = 128 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
HEX_SHA = re.compile(r'[0-9a-f]{64}')
COMMIT = re.compile(r'[0-9a-f]{40}')
VERSION = re.compile(r'v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def safe_relative(name):
    path = PurePosixPath(name)
    if (path.is_absolute() or not path.parts or str(path) != name or '..' in path.parts
        or any(part.startswith('.') for part in path.parts) or '\\' in name
        or any(part.lower() in {'certs', 'secrets', 'credentials', 'shared_to_phone', 'downloads'} for part in path.parts)
        or path.suffix.lower() in {'.key', '.pem', '.crt', '.p12', '.pfx', '.jks'}):
        raise ValueError(f'Forbidden candidate member path: {name}')
    return path


def real_absolute(path, *, directory=False):
    path = Path(path)
    if path.anchor != '/' or path == Path('/') or '..' in path.parts:
        raise ValueError('Use an explicit absolute non-root path without aliases')
    current = Path('/')
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise ValueError(f'Refusing symlinked path: {current}')
    if path.resolve() != path:
        raise ValueError(f'Refusing aliased path: {path}')
    if directory and not path.is_dir():
        raise ValueError(f'Expected an existing directory: {path}')
    return path


def read_regular(path, mode, budget=MAX_FILE):
    path = real_absolute(path)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != mode or not 0 < before.st_size <= min(MAX_FILE, budget)):
        raise ValueError(f'Expected a nonempty, singly linked regular file with mode {mode:04o}: {path}')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_mode, opened.st_nlink) != (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode, before.st_nlink):
            raise ValueError(f'Candidate input changed before reading: {path}')
        data = handle.read(min(MAX_FILE, budget) + 1)
        after = os.fstat(handle.fileno())
        if len(data) != before.st_size or (after.st_size, after.st_mtime_ns, after.st_mode, after.st_nlink) != (
            before.st_size, before.st_mtime_ns, before.st_mode, before.st_nlink):
            raise ValueError(f'Candidate input changed while reading: {path}')
    return data


def check_overlay_header(data):
    # Identity/architecture guard only: this is not a runnable-binary or build proof.
    if (len(data) < 64 or data[:7] != b'\x7fELF\x02\x01\x01'
        or int.from_bytes(data[16:18], 'little') not in (2, 3)
        or int.from_bytes(data[18:20], 'little') != 62):
        raise ValueError('Overlay must be a dedicated Linux x86-64 ELF build output')


def collect(root, overlay, version, commit, overlay_commit, overlay_digest):
    root = real_absolute(root, directory=True)
    overlay = real_absolute(overlay)
    if overlay.name != 'drap-overlay' or overlay.is_relative_to(root):
        raise ValueError('Supply the freshly built drap-overlay from a separate build staging directory, not the source tree')
    if not VERSION.fullmatch(version) or len(version) > 50:
        raise ValueError('Supply an explicit stable vX.Y.Z candidate version')
    if not COMMIT.fullmatch(commit) or overlay_commit != commit or not HEX_SHA.fullmatch(overlay_digest):
        raise ValueError('Require exact source commit and matching independently recorded fresh-build overlay commit/SHA-256')
    items = {}
    remaining = MAX_TOTAL
    for name, mode in FILES.items():
        relative = safe_relative(name)
        data = read_regular(root.joinpath(*relative.parts), mode, remaining)
        items[name] = (data, mode)
        remaining -= len(data)
    package = json.loads(items['package.json'][0])
    if not isinstance(package, dict) or package.get('name') != 'drap' or package.get('version') != version[1:]:
        raise ValueError('Candidate version must agree with DRAP package.json')
    overlay_data = read_regular(overlay, 0o755, remaining)
    if sha(overlay_data) != overlay_digest:
        raise ValueError('Fresh-build overlay digest does not match the supplied receipt')
    check_overlay_header(overlay_data)
    items[OVERLAY_MEMBER] = (overlay_data, 0o755)
    if sum(len(data) for data, _ in items.values()) > MAX_TOTAL:
        raise ValueError('Candidate input total exceeds the bounded package size')
    return items


def archive_bytes(items, version, commit, overlay_digest):
    # The explicit allowlist is rechecked even when used as a Python helper.
    if not VERSION.fullmatch(version) or len(version) > 50 or not COMMIT.fullmatch(commit) or not HEX_SHA.fullmatch(overlay_digest):
        raise ValueError("Invalid candidate version or build identity")
    if set(items) != set(FILES) | {OVERLAY_MEMBER}:
        raise ValueError('Candidate members must exactly match the reviewed allowlist')
    for name, (data, mode) in items.items():
        safe_relative(name)
        if mode != (0o755 if name == OVERLAY_MEMBER else FILES[name]) or not isinstance(data, bytes) or not 0 < len(data) <= MAX_FILE:
            raise ValueError(f'Unexpected candidate data/mode for {name}')
    if sum(len(data) for data, _ in items.values()) > MAX_TOTAL:
        raise ValueError("Candidate input total exceeds the bounded package size")
    if sha(items[OVERLAY_MEMBER][0]) != overlay_digest:
        raise ValueError('Overlay digest changed before packaging')
    check_overlay_header(items[OVERLAY_MEMBER][0])
    package = json.loads(items['package.json'][0])
    if not isinstance(package, dict) or package.get('name') != 'drap' or package.get('version') != version[1:]:
        raise ValueError('Candidate version must agree with DRAP package.json')
    manifest = {'format': 1, 'candidate_only': True, 'version': version, 'architecture': 'linux-x86_64',
                'source_commit_supplied': commit, 'overlay_sha256_supplied': overlay_digest,
                'scope': 'Reviewed Python-route distribution candidate; not a native runtime or TLS verification',
                'files': [{'path': name, 'mode': f'{mode:04o}', 'sha256': sha(data), 'bytes': len(data)}
                          for name, (data, mode) in sorted(items.items())]}
    output = dict(items)
    output['PACKAGE-MANIFEST.json'] = ((json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode(), 0o644)
    notes = ('LOCAL CANDIDATE ONLY. No certs, keys, user/config state, generated QR, demo videos, or alternate TypeScript/Android route.\n'
             'TLS provisioning and native runtime/installation remain separate release blockers. Do not treat this archive as secure or release-ready.\n'
             'The overlay hash and commit are supplied build metadata, not proof of fresh/native execution.\n'
             'Verify SHA256SUMS after extraction. No install, service, or LAN operations were executed by the packager.\n')
    output['PACKAGE-NOTES.txt'] = (notes.encode(), 0o644)
    output['SHA256SUMS'] = ((''.join(f'{sha(data)}  {name}\n' for name, (data, _) in sorted(output.items()))).encode(), 0o644)
    dirs = {PurePosixPath('drap')}
    for name in output:
        for parent in (PurePosixPath('drap') / name).parents:
            if str(parent) != '.':
                dirs.add(parent)
    raw = io.BytesIO()
    with gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode='w', format=tarfile.USTAR_FORMAT) as tar:
            for directory in sorted(dirs, key=lambda p: (len(p.parts), str(p))):
                item = tarfile.TarInfo(str(directory)); item.type = tarfile.DIRTYPE; item.mode = 0o755; item.mtime = 0
                tar.addfile(item)
            for name, (data, mode) in sorted(output.items()):
                item = tarfile.TarInfo('drap/' + name); item.mode = mode; item.size = len(data); item.mtime = 0
                tar.addfile(item, io.BytesIO(data))
    return raw.getvalue()


def write_pair(out, version, payload):
    out = real_absolute(out, directory=True)
    if not VERSION.fullmatch(version) or len(version) > 50:
        raise ValueError("Invalid candidate output version")
    filename = f'drap-{version}-linux-x86_64.candidate.tar.gz'
    paths = [(out/filename, payload), (out/(filename+'.sha256'), f'{sha(payload)}  {filename}\n'.encode())]
    if any(path.exists() or path.is_symlink() for path, _ in paths):
        raise FileExistsError('Candidate output already exists; choose an empty output directory')
    created = []
    try:
        for path, data in paths:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, 'wb') as handle:
                info = os.fstat(handle.fileno())
                created.append((path, info.st_dev, info.st_ino, data))
                handle.write(data)
                handle.flush()
                os.fchmod(handle.fileno(), 0o644)
    except BaseException:
        for path, dev, ino, expected in reversed(created):
            try:
                current = path.lstat()
                if stat.S_ISREG(current.st_mode) and (current.st_dev,current.st_ino) == (dev,ino) and expected.startswith(path.read_bytes()):
                    path.unlink()
            except OSError:
                pass
        raise
    return paths[0][0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--version', required=True, help='explicit stable candidate tag; must match package.json')
    parser.add_argument('--source-commit', required=True, help='verified checkout commit, 40 lowercase hex characters')
    parser.add_argument('--overlay', type=Path, required=True, help='fresh drap-overlay in separate build staging')
    parser.add_argument('--overlay-built-from', required=True, help='source commit recorded by the fresh build')
    parser.add_argument('--overlay-sha256', required=True, help='SHA-256 recorded for that fresh build artifact')
    parser.add_argument('--output-dir', type=Path, required=True, help='existing local directory for new candidate pair')
    args = parser.parse_args()
    try:
        items = collect(args.source_root,args.overlay,args.version,args.source_commit,args.overlay_built_from,args.overlay_sha256)
        payload = archive_bytes(items,args.version,args.source_commit,args.overlay_sha256)
        result = write_pair(args.output_dir,args.version,payload)
        print(json.dumps({'status':'local_candidate_only','archive':str(result),'sha256':sha(payload),
                          'runtime_verified':False,'tls_verified':False,'published':False}, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f'DRAP packaging held: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
