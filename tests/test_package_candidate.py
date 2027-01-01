"""Fabricated harmless fixtures only; no actual DRAP binaries, runtime or keys."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1]/'scripts/package_candidate.py'
SPEC = importlib.util.spec_from_file_location('drap_packager',SCRIPT)
packager = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(packager)
COMMIT = '1' * 40
VERSION = 'v1.2.3'


def fake_header(machine=62):
    # Deliberately not a real executable. The structural header is synthetic.
    b=bytearray(64);b[:7]=b'\x7fELF\x02\x01\x01';b[16:18]=(2).to_bytes(2,'little');b[18:20]=machine.to_bytes(2,'little')
    return bytes(b)+b'fictional-not-runnable-overlay'


class PackageCandidateTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix='drap-package-fixture-'); self.addCleanup(t.cleanup); self.root=Path(t.name)
        self.source=self.root/'fabricated-source';self.source.mkdir()
        self.build=self.root/'fabricated-build';self.build.mkdir()
        self.output=self.root/'output';self.output.mkdir()
        self.home=self.root/'home';self.home.mkdir()
        for name,mode in packager.FILES.items():
            p=self.source/name;p.parent.mkdir(parents=True,exist_ok=True)
            payload=json.dumps({'name':'drap','version':'1.2.3'}).encode() if name=='package.json' else f'Fictional harmless fixture for {name}\n'.encode()
            p.write_bytes(payload);p.chmod(mode)
        self.overlay=self.build/'drap-overlay';self.overlay.write_bytes(fake_header());self.overlay.chmod(0o755)
        self.digest=hashlib.sha256(self.overlay.read_bytes()).hexdigest()
        # Fake names only; the helper must not read or copy any of these paths.
        for name in ['certs/server.key','certs/server.crt','client/session.key','client/qr_connect.png','.env','bin/drap-overlay','media/demo.mp4','shared_to_phone/private.txt','docs/unreviewed.txt']:
            p=self.source/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('FAKE EXCLUDED FILE; MUST NOT DISTRIBUTE')

    def run_cli(self,success=True,overrides=None):
        args={'--source-root':self.source,'--version':VERSION,'--source-commit':COMMIT,'--overlay':self.overlay,
              '--overlay-built-from':COMMIT,'--overlay-sha256':self.digest,'--output-dir':self.output}
        args.update(overrides or {})
        # All output writes remain inside this unique fixture, even in negative tests.
        self.assertTrue(Path(args['--output-dir']).resolve().is_relative_to(self.root))
        argv=[sys.executable,'-B',str(SCRIPT)]+[str(x) for k,v in args.items() for x in (k,v)]
        r=subprocess.run(argv,cwd=self.home,env={'PATH':os.defpath,'HOME':str(self.home),'PYTHONDONTWRITEBYTECODE':'1'},text=True,capture_output=True,timeout=10)
        self.assertEqual(r.returncode,0 if success else 1,r.stdout+r.stderr)
        self.assertEqual(list(self.home.iterdir()),[])
        if success:return json.loads(r.stdout)
        self.assertIn('DRAP packaging held:',r.stderr)
        return r.stderr

    def test_coherent_allowlist_deterministic_archive_modes_checksums(self):
        report=self.run_cli(); p=Path(report['archive']); self.assertFalse(report['published']);self.assertFalse(report['runtime_verified']);self.assertFalse(report['tls_verified'])
        data=p.read_bytes();self.assertEqual(hashlib.sha256(data).hexdigest(),report['sha256'])
        self.assertEqual((self.output/(p.name+'.sha256')).read_text(),report['sha256']+'  '+p.name+'\n')
        expected=set(packager.FILES)|{packager.OVERLAY_MEMBER,'PACKAGE-MANIFEST.json','PACKAGE-NOTES.txt','SHA256SUMS'}
        with tarfile.open(p,'r:gz') as tar:
            members=tar.getmembers();actual={m.name.removeprefix('drap/') for m in members if m.isfile()}
            self.assertEqual(actual,expected);self.assertEqual(len({m.name for m in members}),len(members));self.assertTrue(all(m.isfile() or m.isdir() for m in members))
            self.assertNotIn('certs/server.key',actual);self.assertNotIn('client/session.key',actual)
            contents={n:tar.extractfile('drap/'+n).read() for n in actual}
            for name,mode in packager.FILES.items():
                self.assertEqual(contents[name],(self.source/name).read_bytes());self.assertEqual(tar.getmember('drap/'+name).mode,mode)
            self.assertEqual(contents['bin/drap-overlay'],self.overlay.read_bytes());self.assertEqual(tar.getmember('drap/bin/drap-overlay').mode,0o755)
            manifest=json.loads(contents['PACKAGE-MANIFEST.json']);self.assertEqual({f['path'] for f in manifest['files']},set(packager.FILES)|{'bin/drap-overlay'})
            seen=set()
            for line in contents['SHA256SUMS'].decode().splitlines():
                digest,name=line.split('  ',1);self.assertEqual(hashlib.sha256(contents[name]).hexdigest(),digest);seen.add(name)
            self.assertEqual(seen,actual-{'SHA256SUMS'})
        other=self.root/'second-output';other.mkdir();r=self.run_cli(overrides={'--output-dir':other});self.assertEqual(data,Path(r['archive']).read_bytes())
        # Unchanged archive cannot be clobbered by another invocation.
        self.run_cli(success=False);self.assertEqual(p.read_bytes(),data)

    def test_missing_required_share_or_client_assets_fails_before_output(self):
        for name in ['share.sh','client/sw.js','client/icon-512.png']:
            p=self.source/name;original=p.read_bytes();mode=stat.S_IMODE(p.stat().st_mode);p.unlink()
            self.run_cli(success=False);self.assertEqual(list(self.output.iterdir()),[])
            p.write_bytes(original);p.chmod(mode)

    def test_symlink_hardlink_and_wrong_mode_refused_without_reading_fake_keys(self):
        target=self.source/'client/app.js';old=target.read_bytes();target.unlink();fake=self.source/'certs/server.key'
        target.symlink_to(fake);self.run_cli(success=False);target.unlink()
        os.link(fake,target);self.run_cli(success=False);target.unlink()
        target.write_bytes(old);target.chmod(0o755);self.run_cli(success=False)
        self.assertEqual(list(self.output.iterdir()),[])
        self.assertEqual(fake.read_text(),'FAKE EXCLUDED FILE; MUST NOT DISTRIBUTE')
        for name in ['certs/server.key','client/session.pem','../secret.key','.env','shared_to_phone/foo']:
            with self.assertRaises(ValueError):packager.safe_relative(name)
        items={n:(b'fictional',m) for n,m in packager.FILES.items()};items[packager.OVERLAY_MEMBER]=(b'fictional',0o755);items['certs/fake.key']=(b'fictional',0o644)
        with self.assertRaises(ValueError):packager.archive_bytes(items,VERSION,COMMIT,hashlib.sha256(b'fictional').hexdigest())

    def test_overlay_requires_separate_explicit_matching_build_receipt_and_header(self):
        for kwargs in [{'--overlay':self.source/'bin/drap-overlay'}, {'--overlay-built-from':'2'*40}, {'--overlay-sha256':'0'*64}, {'--source-commit':'invalid'}]:
            self.run_cli(success=False,overrides=kwargs);self.assertEqual(list(self.output.iterdir()),[])
        original=self.overlay.read_bytes();self.overlay.chmod(0o644);self.run_cli(success=False)
        self.overlay.chmod(0o755);self.overlay.write_bytes(fake_header(183));self.run_cli(success=False,overrides={'--overlay-sha256':hashlib.sha256(self.overlay.read_bytes()).hexdigest()})
        self.overlay.unlink();self.run_cli(success=False);self.assertEqual(list(self.output.iterdir()),[])

    def test_pair_write_failure_cleans_only_own_archive(self):
        real_open=os.open
        conflict=self.output/'drap-v1.2.3-linux-x86_64.candidate.tar.gz.sha256'
        def racing_open(path, flags, mode):
            if Path(path)==conflict:
                conflict.write_text('unrelated newly created checksum')
                raise FileExistsError('synthetic second output conflict')
            return real_open(path,flags,mode)
        with patch.object(packager.os,'open',side_effect=racing_open):
            with self.assertRaises(FileExistsError):
                packager.write_pair(self.output,VERSION,b'harmless synthetic archive')
        self.assertEqual(list(self.output.iterdir()),[conflict])
        self.assertEqual(conflict.read_text(),'unrelated newly created checksum')

    def test_candidate_version_match_and_output_conflict_fail_closed(self):
        for version in ['v1.2.4','v01.2.3','v1.2.3-beta','../bad']:
            self.run_cli(success=False,overrides={'--version':version})
        occupied=self.output/'drap-v1.2.3-linux-x86_64.candidate.tar.gz.sha256';occupied.write_text('unrelated existing checksum')
        self.run_cli(success=False);self.assertEqual(occupied.read_text(),'unrelated existing checksum');self.assertEqual(list(self.output.iterdir()),[occupied])
        linked=self.root/'linked-output';linked.symlink_to(self.output,target_is_directory=True)
        self.run_cli(success=False,overrides={'--output-dir':linked});self.assertEqual(list(self.output.iterdir()),[occupied])


if __name__=='__main__':unittest.main()
