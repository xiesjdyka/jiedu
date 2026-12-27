"""Release fixtures use temporary synthetic keys and never contact a server."""
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from desktop import build_signed_update as builder
from desktop import update_release as release
from desktop import release_version


class ReleaseToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='release-tools-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = Ed25519PrivateKey.generate()
        self.key_path = self.root / 'private' / 'fixture.pem'
        self.key_path.parent.mkdir()
        self.key_path.write_bytes(self.key.private_bytes(serialization.Encoding.PEM,
                                                       serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
        self.previous = self.program('previous', '2.0.0')
        self.source = self.program('source', '2.0.1')
        # Syntax-only synthetic HTTPS addresses. No DNS lookup or connection is made.
        self.url = 'https://updates.example/releases/2.0.1.jiedu'
        self.config = {'format': release.FORMAT, 'channel': 'preview',
                       'test_only': True,
                       'manifest_url': 'https://updates.example/channel.json',
                       'asset_hosts': ['updates.example'],
                       'program_asset_url': self.url,
                       'installer_asset_url': 'https://updates.example/setup.exe'}
        self.runtime = self.root / 'runtime.json'
        self.runtime.write_text(json.dumps([{'path': 'python.exe', 'sha256': 'a' * 64,
                                            'bytes': 123}]), 'utf-8')
        self.shell = self.root / 'current-shell.exe'
        self.previous_shell = self.root / 'previous-shell.exe'
        for path in [self.shell, self.previous_shell]:
            path.write_bytes(b'MZ synthetic shell bytes, never executed')

    def program(self, name, version):
        root = self.root / name
        contents = {'VERSION': version,
                    'pyproject.toml': '[project]\nversion="' + version + '"\n',
                    'requirements.lock.txt': 'synthetic-dependency==1\n',
                    'knowledge_bridge/__init__.py': '__version__ = "' + version + '"\n',
                    'knowledge_bridge/update-public-key.txt': base64.b64encode(
                        self.key.public_key().public_bytes_raw()).decode('ascii'),
                    'static/app.js': '/* synthetic ' + version + ' */',
                    'desktop/Cargo.toml': '[package]\nversion="1.0.0"\n',
                    'desktop/Cargo.lock': '[[package]]\nname = "jiedu-desktop"\nversion = "1.0.0"\n',
                    'desktop/tauri.conf.json': '{"version":"1.0.0"}', 'desktop/build.rs': '// build',
                    'desktop/build_native.py': '# synthetic native build script',
                    'desktop/icon_assets.py': '# synthetic icon build input',
                    'desktop/installer.iss': ('; \\.jiedu\\program\\VERSION\nAppVersion={#ReleaseVersion}\n'
                                              'VersionInfoVersion={#ReleaseFileVersion}\n'
                                              'VersionInfoProductVersion={#ReleaseFileVersion}\n'
                                              'VersionInfoProductTextVersion={#ReleaseVersion}\n'
                                              'OutputBaseFilename=Jiedu-{#ReleaseVersion}-windows-x64-setup\n'),
                    'desktop/src/main.rs': '// shell', 'desktop/ui/index.html': '<html></html>',
                    'desktop/icons/icon.ico': 'synthetic icon'}
        for path, body in contents.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, 'utf-8')
        (root / 'public-source-files.txt').write_text(
            '\n'.join(sorted([*contents, 'public-source-files.txt'])) + '\n', 'utf-8')
        return root

    def build(self, **kwargs):
        params = dict(runtime_manifest=self.runtime, previous_runtime_manifest=self.runtime,
                      test_only=True, native_exe=self.shell, previous_native_exe=self.previous_shell)
        params.update(kwargs)
        return builder.build(self.source, self.previous, self.key_path, self.root / 'output',
                             self.url, self.config['asset_hosts'], **params)

    def test_icon_assets_change_requires_full_installer_even_with_identical_native_exe(self):
        self.assertEqual(self.shell.read_bytes(),self.previous_shell.read_bytes())
        (self.source/'desktop/icon_assets.py').write_text('# changed synthetic native icon input','utf-8')
        with self.assertRaisesRegex(ValueError,'Native build inputs changed.*full installer'):
            self.build()
        self.assertFalse((self.root/'output').exists())

    def test_signed_full_installer_channel_uses_expected_key_hash_version_and_no_execution(self):
        installer=self.root/'Jiedu-2.0.1-windows-x64-setup.exe'
        installer.write_bytes(b'MZ synthetic installer never executed')
        with patch.object(release,'pe_product_version',return_value='2.0.1'), \
             patch.object(release,'authenticode',return_value={'status':'NotSigned'}):
            envelope=builder.build_installer(self.source,installer,self.key_path,self.root/'full-output',self.config,test_only=True)
            report=release.verify_installer(self.config,self.previous,installer,envelope,test_only=True)
        self.assertTrue(report['offline_checks_passed'])
        self.assertFalse(report['authenticode_required'])
        self.assertEqual(report['kind'],'complete-installer')
        installer.write_bytes(b'MZ changed')
        with self.assertRaises(ValueError):
            release.verify_installer(self.config,self.previous,installer,envelope,test_only=True)

    def resign(self, path, **changes):
        envelope = json.loads(path.read_text('utf-8'))
        record = json.loads(base64.b64decode(envelope['payload']))
        record.update(changes)
        payload = json.dumps(record).encode('utf-8')
        path.write_text(json.dumps({'payload': base64.b64encode(payload).decode('ascii'),
                                   'signature': base64.b64encode(self.key.sign(payload)).decode('ascii')}),
                        'utf-8')

    def test_real_builder_and_offline_verifier_use_only_allowlisted_program_files(self):
        hidden = self.source / 'knowledge_bridge/unreviewed.txt'
        hidden.write_text('DO_NOT_PACKAGE', 'utf-8')
        (self.source / 'config.json').write_text('DO_NOT_PACKAGE', 'utf-8')
        package = self.build()
        with zipfile.ZipFile(package) as archive:
            names = archive.namelist()
            self.assertNotIn('program/knowledge_bridge/unreviewed.txt', names)
            self.assertNotIn('program/config.json', names)
            self.assertFalse(any(n.startswith('program/desktop/') for n in names))
            self.assertIn('program/VERSION', names)
            self.assertNotIn('program/knowledge_bridge/update-public-key.txt', names)
        with patch('httpx.Client', side_effect=AssertionError('network forbidden')):
            result = release.verify_program(self.config, self.previous, package,
                                            package.parent / 'channel.json', test_only=True)
        self.assertTrue(result['offline_checks_passed'])
        self.assertFalse(result['public_channel_live'])
        self.assertTrue(result['owner_address_review_required'])
        self.assertEqual((self.previous / 'VERSION').read_text(), '2.0.0')

    def test_placeholder_local_credential_and_non_https_addresses_rejected(self):
        urls = ['', 'http://updates.example/x', 'https://example.com/x',
                'https://cdn.example.net/x', 'https://updates.test/x', 'https://updates.invalid/x',
                'https://localhost/x', 'https://127.0.0.1/x',
                'https://user:secret@updates.example/x',
                'https://updates.example/{repo}/x',
                'https://updates.example/your-repo/x']
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ValueError):
                release.public_release_url(url)
        with self.assertRaises(ValueError):
            release.validate_config(release.config_template())

    def test_unpinned_asset_and_duplicate_hosts_rejected(self):
        with self.assertRaisesRegex(ValueError, 'pinned'):
            release.validate_config({**self.config, 'asset_hosts': ['another.example']}, test_only=True)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            release.validate_hosts(['updates.example', 'UPDATES.EXAMPLE'], test_only=True)

    def test_runtime_change_requires_full_installer_even_when_lock_unchanged(self):
        changed = self.root / 'changed-runtime.json'
        changed.write_text(json.dumps([{'path': 'python.exe', 'sha256': 'b' * 64, 'bytes': 123}]))
        with self.assertRaisesRegex(ValueError, 'runtime changed'):
            self.build(runtime_manifest=changed)
        self.assertFalse((self.root / 'output').exists())

    def test_missing_runtime_inventory_and_changed_native_require_full_installer(self):
        with self.assertRaisesRegex(ValueError, 'inventories are required'):
            self.build(runtime_manifest=None)
        (self.source / 'desktop/src/main.rs').write_text('// changed shell')
        with self.assertRaisesRegex(ValueError, 'Native build inputs changed'):
            self.build()

    def test_program_scope_sync_build_verify_then_real_native_change_is_rejected(self):
        (self.source / 'VERSION').write_text('2.0.1-rc.1\n', 'utf-8')
        (self.source / 'pyproject.toml').write_text('[project]\nversion="2.0.0"\n', 'utf-8')
        (self.source / 'knowledge_bridge/__init__.py').write_text('__version__ = "2.0.0"\n', 'utf-8')
        native_before = release.native_inventory(self.source)
        synced = release_version.sync(self.source, scope='program')
        self.assertTrue(synced['passed'])
        self.assertEqual(release.program_version(self.source), '2.0.1-rc.1')
        self.assertEqual(release.native_inventory(self.source), native_before)
        with self.assertRaises(ValueError):
            release_version.check(self.source, scope='full')
        package = self.build()
        verified = release.verify_program(self.config, self.previous, package,
                                          package.parent / 'channel.json', test_only=True)
        self.assertTrue(verified['offline_checks_passed'])
        self.assertEqual(verified['version'], '2.0.1-rc.1')
        (self.source / 'desktop/src/main.rs').write_text('// genuine native change', 'utf-8')
        with self.assertRaisesRegex(ValueError, 'Native build inputs changed'):
            self.build()

    def test_allowlist_escape_alias_or_missing_member_is_rejected(self):
        path = self.source / 'public-source-files.txt'
        original = path.read_text('utf-8')
        for added in ['../outside.txt', 'static/app.js', 'static/APP.js', 'static/missing.js']:
            path.write_text(original + added + '\n', 'utf-8')
            with self.subTest(added=added), self.assertRaises(ValueError):
                self.build()
        path.write_text(original, 'utf-8')

    def test_private_key_and_output_must_be_outside_source(self):
        with self.assertRaisesRegex(ValueError, 'outside source'):
            builder.build(self.source, self.previous, self.source / 'private.pem',
                          self.root / 'out', self.url, self.config['asset_hosts'])
        with self.assertRaisesRegex(ValueError, 'outside source'):
            builder.build(self.source, self.previous, self.key_path,
                          self.source / 'out', self.url, self.config['asset_hosts'])

    def test_wrong_signing_key_and_version_mismatch_rejected(self):
        wrong = Ed25519PrivateKey.generate()
        self.key_path.write_bytes(wrong.private_bytes(serialization.Encoding.PEM,
                                                     serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))
        with self.assertRaisesRegex(ValueError, 'installed trust key'):
            self.build()
        (self.source / 'VERSION').write_text('9.0.0')
        with self.assertRaisesRegex(ValueError, 'VERSION'):
            self.build()

    def test_gzip_runtime_inventory_is_equivalent_and_case_alias_is_rejected(self):
        compressed = self.root / 'runtime.json.gz'
        with gzip.open(compressed, 'wb') as stream:
            stream.write(self.runtime.read_bytes())
        self.assertEqual(release.runtime_inventory(compressed), release.runtime_inventory(self.runtime))
        rows = json.loads(self.runtime.read_text())
        rows.append({**rows[0], 'path': 'PYTHON.exe'})
        self.runtime.write_text(json.dumps(rows))
        with self.assertRaisesRegex(ValueError, 'aliased'):
            release.runtime_inventory(self.runtime)

    def test_unsigned_or_bad_channel_is_rejected(self):
        package = self.build()
        envelope = package.parent / 'channel.json'
        original = envelope.read_text('utf-8')
        for body in [{}, {'payload': base64.b64encode(b'{}').decode(), 'signature': ''}]:
            envelope.write_text(json.dumps(body), 'utf-8')
            with self.assertRaisesRegex(ValueError, '校验失败'):
                release.verify_program(self.config, self.previous, package, envelope, test_only=True)
        envelope.write_text(original, 'utf-8')
        self.resign(envelope, expires_at='2000-01-01T00:00:00Z')
        with self.assertRaises(ValueError):
            release.verify_program(self.config, self.previous, package, envelope, test_only=True)

    def test_signed_version_hash_or_exact_asset_mismatch_rejected(self):
        package = self.build()
        envelope = package.parent / 'channel.json'
        original = envelope.read_text('utf-8')
        for changes, message in [({'version': '2.0.2'}, 'version'),
                                 ({'sha256': 'a' * 64}, 'SHA256'),
                                 ({'url': self.url + '?other=1'}, 'URL')]:
            envelope.write_text(original, 'utf-8')
            self.resign(envelope, **changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                release.verify_program(self.config, self.previous, package, envelope, test_only=True)

    def test_unsigned_program_package_rejected_even_with_valid_channel_signature(self):
        package = self.build()
        unsigned = package.parent / 'unsigned.jiedu'
        with zipfile.ZipFile(package) as original, zipfile.ZipFile(unsigned, 'w') as output:
            for name in original.namelist():
                if name != 'signature.txt':
                    output.writestr(name, original.read(name))
        envelope = package.parent / 'channel.json'
        self.resign(envelope, sha256=release.file_digest(unsigned), size=unsigned.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'signature/member'):
            release.verify_program(self.config, self.previous, unsigned, envelope, test_only=True)

    def installer(self):
        path = self.root / 'Jiedu-2.0.1-windows-x64-setup.exe'
        path.write_bytes(b'MZ synthetic fixture, not an executable installer')
        return path, release.file_digest(path)

    def test_unsigned_manual_preview_installer_keeps_warning_without_forcing_certificate(self):
        path, digest = self.installer()
        with patch.object(release, 'pe_product_version', return_value='2.0.1'), \
                patch.object(release, 'authenticode', return_value={'status': 'NotSigned', 'signer_thumbprint': None}):
            result = release.installer_checklist(path, '2.0.1', digest, config=self.config, test_only=True)
        self.assertTrue(result['candidate_integrity_checks_passed'])
        self.assertTrue(result['offline_checks_passed'])
        self.assertFalse(result['formal_preflight_passed'])
        self.assertFalse(result['authenticode_required'])
        self.assertIn('Authenticode', result['warnings'][0])
        self.assertFalse(result['public_channel_live'])

    def test_installer_wrong_hash_and_pe_version_rejected(self):
        path, digest = self.installer()
        with patch.object(release, 'pe_product_version') as version:
            with self.assertRaisesRegex(ValueError, 'SHA256'):
                release.installer_checklist(path, '2.0.1', 'a' * 64)
            version.assert_not_called()
        with patch.object(release, 'pe_product_version', return_value='2.0.0'):
            with self.assertRaisesRegex(ValueError, 'ProductVersion'):
                release.installer_checklist(path, '2.0.1', digest)

    def test_installer_config_still_required_and_mocked_trusted_signature_only_silences_warning(self):
        path, digest = self.installer()
        # This unit fixture does not create a certificate or sign a real executable.
        with patch.object(release, 'pe_product_version', return_value='2.0.1'), \
                patch.object(release, 'authenticode', return_value={'status': 'Valid', 'signer_thumbprint': 'synthetic-unit-test'}):
            self.assertFalse(release.installer_checklist(path, '2.0.1', digest)['formal_preflight_passed'])
            result = release.installer_checklist(path, '2.0.1', digest, config=self.config, test_only=True)
        self.assertTrue(result['offline_checks_passed'])
        self.assertFalse(result['formal_preflight_passed'])
        self.assertEqual(result['warnings'], [])
        self.assertFalse(result['published'])
        self.assertFalse(result['public_channel_live'])

    def test_cli_unsigned_installer_writes_warning_report_for_manual_preview(self):
        path, digest = self.installer()
        report = self.root / 'installer-report.json'
        config = self.root / 'config.json'
        config.write_text(json.dumps(self.config), 'utf-8')
        with patch.object(release, 'pe_product_version', return_value='2.0.1'), \
                patch.object(release, 'authenticode', return_value={'status': 'NotSigned'}), \
                redirect_stdout(StringIO()):
            result = release.main(['installer-checklist', '--installer', str(path),
                                   '--version', '2.0.1', '--sha256', digest,
                                   '--config', str(config), '--report', str(report), '--test-only'])
        self.assertEqual(result, 0)
        saved = json.loads(report.read_text())
        self.assertTrue(saved['offline_checks_passed'])
        self.assertFalse(saved['formal_preflight_passed'])
        self.assertTrue(saved['warnings'])

    def test_test_only_requires_marker_and_reserved_or_loopback_https(self):
        with self.assertRaisesRegex(ValueError, 'test_only'):
            release.validate_config(self.config)
        for url in ['https://updates.example/x', 'https://127.0.0.1:8443/x']:
            self.assertEqual(release.public_release_url(url, test_only=True), url)
            with self.assertRaises(ValueError):
                release.public_release_url(url)
        with self.assertRaises(ValueError):
            release.public_release_url('https://github.com/x', test_only=True)

    def test_test_only_cannot_use_the_shipping_trust_key(self):
        key = base64.b64encode(release.trust_key(release.TOOL_SOURCE)).decode('ascii')
        for root in [self.source, self.previous]:
            (root / 'knowledge_bridge/update-public-key.txt').write_text(key, 'ascii')
        with self.assertRaisesRegex(ValueError, 'shipping trust key'):
            self.build()

    def test_native_build_script_change_requires_full_installer(self):
        (self.source / 'desktop/build_native.py').write_text('# actual builder change', 'utf-8')
        with self.assertRaisesRegex(ValueError, 'Native build inputs changed'):
            self.build()

    def test_missing_or_different_native_exe_requires_full_installer(self):
        with self.assertRaisesRegex(ValueError, 'Both native EXE files'):
            self.build(native_exe=None)
        self.shell.write_bytes(b'MZ changed synthetic shell')
        with self.assertRaisesRegex(ValueError, 'Native EXE bytes changed'):
            self.build()

    @unittest.skipUnless(os.name == 'nt', 'Windows signature adapter')
    def test_empty_signature_adapter_result_cannot_be_reported_as_a_success(self):
        path, _ = self.installer()
        with patch.object(release.subprocess, 'run', return_value=SimpleNamespace(
                returncode=0, stdout=b'{"status":""}', stderr=b'')):
            with self.assertRaisesRegex(ValueError, 'not readable'):
                release.authenticode(path)

    def _create_component_dirs(self):
        from knowledge_bridge import local_ocr
        ocr_blobs = {
            name: f'synthetic-onnx-payload-{idx}'.encode('utf-8')
            for idx, name in enumerate(local_ocr.MODEL_HASHES, 1)
        }
        ocr_hashes = {
            name: hashlib.sha256(blob).hexdigest()
            for name, blob in ocr_blobs.items()
        }

        sem_dir = self.root / 'src_semantic_runtime'
        for pkg in ('numpy', 'lancedb', 'torch', 'sentence_transformers'):
            p = sem_dir / 'site-packages' / pkg / '__init__.py'
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f'# stub {pkg}\n', 'utf-8')
        (sem_dir / 'site-packages' / 'wo132d_interop_probe.py').write_text('PROBE = "ok"\n', 'utf-8')

        bge_dir = self.root / 'src_bge_m3'
        bge_dir.mkdir(parents=True, exist_ok=True)
        (bge_dir / 'config.json').write_text('{"hidden_size": 1024}\n', 'utf-8')
        (bge_dir / 'modules.json').write_text('[{"idx": 0}]\n', 'utf-8')
        (bge_dir / 'model.safetensors').write_bytes(b'SAFETENSORS_SYNTHETIC_WEIGHTS')

        ocr_dir = self.root / 'src_ocr_runtime'
        (ocr_dir / 'python').mkdir(parents=True, exist_ok=True)
        (ocr_dir / 'python' / 'python.exe').write_bytes(b'MZ_SYNTHETIC_OCR_PYTHON')
        (ocr_dir / 'models').mkdir(parents=True, exist_ok=True)
        for name, blob in ocr_blobs.items():
            (ocr_dir / 'models' / name).write_bytes(blob)

        return {'semantic_runtime': sem_dir, 'bge_m3': bge_dir, 'ocr_runtime': ocr_dir}, ocr_hashes

    def test_core_lockfile_change_or_omission_requires_full_installer(self):
        from knowledge_bridge import desktop_update
        # 1. Presence transition (previous lacks requirements-core.lock.txt, source adds it) -> full installer
        (self.source / 'requirements-core.lock.txt').write_text('httpx==0.28.1\n', 'utf-8')
        allow = self.source / 'public-source-files.txt'
        allow.write_text(allow.read_text('utf-8') + 'requirements-core.lock.txt\n', 'utf-8')
        with self.assertRaisesRegex(ValueError, 'Core dependencies changed.*full installer'):
            self.build()

        # 2. Both have matching requirements-core.lock.txt -> program-only build succeeds & includes it
        (self.previous / 'requirements-core.lock.txt').write_text('httpx==0.28.1\n', 'utf-8')
        prev_allow = self.previous / 'public-source-files.txt'
        prev_allow.write_text(prev_allow.read_text('utf-8') + 'requirements-core.lock.txt\n', 'utf-8')
        pkg = self.build()
        with zipfile.ZipFile(pkg) as zf:
            self.assertIn('program/requirements-core.lock.txt', zf.namelist())

        # 3. Byte diff in requirements-core.lock.txt -> rejected by builder AND desktop_update.inspect_package
        (self.source / 'requirements-core.lock.txt').write_text('httpx==0.28.2\n', 'utf-8')
        with self.assertRaisesRegex(ValueError, 'Core dependencies changed.*full installer'):
            builder.build(
                self.source, self.previous, self.key_path, self.root / 'output2',
                self.url, self.config['asset_hosts'],
                runtime_manifest=self.runtime, previous_runtime_manifest=self.runtime,
                test_only=True, native_exe=self.shell, previous_native_exe=self.previous_shell,
            )

        # 4. desktop_update.inspect_package rejects omitted or changed requirements-core.lock.txt
        files_omitted = {'static/app.js': b'new'}
        manifest_omitted = json.dumps({
            'format': 'jiedu-program-update-v1', 'version': '2.0.1',
            'files': {n: hashlib.sha256(v).hexdigest() for n, v in files_omitted.items()},
        }).encode('utf-8')
        omitted_pkg = self.root / 'omitted-core-lock.jiedu'
        with zipfile.ZipFile(omitted_pkg, 'w') as zf:
            zf.writestr('manifest.json', manifest_omitted)
            zf.writestr('signature.txt', base64.b64encode(self.key.sign(manifest_omitted)))
            for n, v in files_omitted.items():
                zf.writestr('program/' + n, v)
        with self.assertRaisesRegex(ValueError, '更新运行环境.*完整安装器'):
            desktop_update.inspect_package(omitted_pkg, self.previous)

        files_changed = {
            'VERSION': b'2.0.1',
            'pyproject.toml': b'[project]\nversion="2.0.1"\n',
            'requirements-core.lock.txt': b'httpx==9.9.9\n',
        }
        manifest_changed = json.dumps({
            'format': 'jiedu-program-update-v1', 'version': '2.0.1',
            'files': {n: hashlib.sha256(v).hexdigest() for n, v in files_changed.items()},
        }).encode('utf-8')
        changed_pkg = self.root / 'changed-core-lock.jiedu'
        with zipfile.ZipFile(changed_pkg, 'w') as zf:
            zf.writestr('manifest.json', manifest_changed)
            zf.writestr('signature.txt', base64.b64encode(self.key.sign(manifest_changed)))
            for n, v in files_changed.items():
                zf.writestr('program/' + n, v)
        with self.assertRaisesRegex(ValueError, '更新运行环境.*完整安装器'):
            desktop_update.inspect_package(changed_pkg, self.previous)

    def test_pack_component_deterministic_and_rejects_unsafe_inputs(self):
        from knowledge_bridge import local_ocr
        dirs, ocr_hashes = self._create_component_dirs()

        with patch.dict(local_ocr.MODEL_HASHES, ocr_hashes, clear=True):
            # Deterministic packing for all 3 components
            z1 = builder.pack_component('bge_m3', dirs['bge_m3'], self.root / 'bge1.zip')
            z2 = builder.pack_component('bge_m3', dirs['bge_m3'], self.root / 'bge2.zip')
            self.assertEqual(z1['sha256'], z2['sha256'])
            self.assertEqual(z1['download_bytes'], z2['download_bytes'])
            self.assertEqual(z1['install_bytes'], z2['install_bytes'])

            sem_info = builder.pack_component('semantic_runtime', dirs['semantic_runtime'], self.root / 'sem.zip')
            self.assertGreater(sem_info['files'], 0)
            ocr_info = builder.pack_component('ocr_runtime', dirs['ocr_runtime'], self.root / 'ocr.zip')
            self.assertGreater(ocr_info['files'], 0)

            # Reject output inside component dir
            with self.assertRaisesRegex(ValueError, 'outside the component directory'):
                builder.pack_component('bge_m3', dirs['bge_m3'], dirs['bge_m3'] / 'inside.zip')

            # Reject top-level control markers (.pending-remove / .installed.json)
            for marker in ('.pending-remove', '.installed.json'):
                marker_path = dirs['bge_m3'] / marker
                marker_path.write_text('{}', 'utf-8')
                try:
                    with self.assertRaisesRegex(ValueError, 'control marker'):
                        builder.pack_component('bge_m3', dirs['bge_m3'], self.root / f'bad-{marker}.zip')
                finally:
                    marker_path.unlink(missing_ok=True)

            # Reject Windows reserved names (e.g. COM0.txt, CONIN$.txt)
            reserved = dirs['bge_m3'] / 'COM0.txt'
            reserved.write_text('bad', 'utf-8')
            try:
                with self.assertRaisesRegex(ValueError, 'reserved name'):
                    builder.pack_component('bge_m3', dirs['bge_m3'], self.root / 'bad-reserved.zip')
            finally:
                reserved.unlink(missing_ok=True)

            # Reject OCR model hash mismatch
            first_model = next(iter(ocr_hashes))
            orig_bytes = (dirs['ocr_runtime'] / 'models' / first_model).read_bytes()
            (dirs['ocr_runtime'] / 'models' / first_model).write_bytes(b'corrupted-onnx')
            try:
                with self.assertRaisesRegex(ValueError, '校验不通过'):
                    builder.pack_component('ocr_runtime', dirs['ocr_runtime'], self.root / 'bad-ocr.zip')
            finally:
                (dirs['ocr_runtime'] / 'models' / first_model).write_bytes(orig_bytes)

            # Reject linked file inside component tree
            with patch('knowledge_bridge.package_layout._is_link_or_junction',
                       side_effect=lambda p: Path(p).name == 'config.json'):
                with self.assertRaises(ValueError):
                    builder.pack_component('bge_m3', dirs['bge_m3'], self.root / 'bad-link.zip')

    def test_extensions_manifest_verify_extensions_and_runtime_e2e_interop(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import subprocess
        import sys
        from threading import Thread
        import time
        from knowledge_bridge import extension_manager as em
        from knowledge_bridge import local_ocr

        dirs, ocr_hashes = self._create_component_dirs()
        artifacts = self.root / 'ext_artifacts'
        artifacts.mkdir()

        with patch.dict(local_ocr.MODEL_HASHES, ocr_hashes, clear=True):
            packed = {
                cid: builder.pack_component(cid, dirs[cid], artifacts / f'{cid}.zip')
                for cid in release.EXTENSION_COMPONENT_IDS
            }

            # Formal URL rule intersection: non-443 port rejected in formal mode
            with self.assertRaisesRegex(ValueError, 'port 443'):
                release.extension_release_url(
                    'https://github.com:8443/org/repo/releases/download/v1.3.2/ocr.zip',
                    ['github.com'],
                    test_only=False,
                )

            # Start real loopback HTTP server serving the exact packed ZIPs & signed extensions.json
            served_files = {
                f'/assets/{cid}.zip': (artifacts / f'{cid}.zip').read_bytes()
                for cid in release.EXTENSION_COMPONENT_IDS
            }

            class _Handler(BaseHTTPRequestHandler):
                def do_GET(self_h):
                    body = served_files.get(self_h.path)
                    if body is None:
                        self_h.send_response(404)
                        self_h.end_headers()
                        return
                    self_h.send_response(200)
                    self_h.send_header('Content-Type', 'application/octet-stream')
                    self_h.send_header('Content-Length', str(len(body)))
                    self_h.send_header('Accept-Ranges', 'bytes')
                    self_h.end_headers()
                    self_h.wfile.write(body)

                def log_message(self_h, *_args):
                    pass

            server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f'http://127.0.0.1:{server.server_port}'
            try:
                ext_cfg = {
                    'format': release.EXTENSIONS_CONFIG_FORMAT,
                    'version': '2.0.1',
                    'channel': 'preview',
                    'test_only': True,
                    'asset_hosts': ['127.0.0.1'],
                    'components': {
                        cid: {
                            'version': '2.0.1',
                            'url': f'{base_url}/assets/{cid}.zip',
                            'file': str(artifacts / f'{cid}.zip'),
                        }
                        for cid in release.EXTENSION_COMPONENT_IDS
                    },
                }

                # Partial manifest rejected by default; allowed only with allow_partial=True
                partial_cfg = {**ext_cfg, 'components': {'ocr_runtime': ext_cfg['components']['ocr_runtime']}}
                with self.assertRaisesRegex(ValueError, 'all 3 components'):
                    builder.build_extensions_manifest(
                        self.source, self.key_path, self.root / 'ext-partial-fail', partial_cfg, test_only=True
                    )
                partial_env = builder.build_extensions_manifest(
                    self.source, self.key_path, self.root / 'ext-partial-ok', partial_cfg,
                    test_only=True, allow_partial=True,
                )
                self.assertTrue(partial_env.is_file())

                # Sign full 3-component extensions.json
                ext_out = self.root / 'ext-signed'
                envelope = builder.build_extensions_manifest(
                    self.source, self.key_path, ext_out, ext_cfg, test_only=True
                )
                self.assertEqual(envelope.name, 'extensions.json')
                served_files['/releases/extensions.json'] = envelope.read_bytes()

                # Verify offline via release.verify_extensions AND CLI verify-extensions
                cfg_no_files = {
                    'format': release.FORMAT,
                    'channel': 'preview',
                    'test_only': True,
                    'manifest_url': f'{base_url}/releases/update.json',
                    'asset_hosts': ['127.0.0.1'],
                    'installer_asset_url': 'https://updates.example/setup.exe',
                }
                # Fail-closed when no local artifacts are supplied
                with self.assertRaisesRegex(ValueError, 'Local extension archive is required'):
                    release.verify_extensions(cfg_no_files, self.source, envelope, test_only=True)

                verified = release.verify_extensions(
                    cfg_no_files, self.source, envelope, artifacts_dir=artifacts, test_only=True
                )
                self.assertTrue(verified['offline_checks_passed'])
                self.assertEqual(set(verified['components']), set(release.EXTENSION_COMPONENT_IDS))

                cfg_file = self.root / 'verify-ext-config.json'
                cfg_file.write_text(json.dumps(cfg_no_files), 'utf-8')
                report_file = self.root / 'verify-ext-report.json'
                with redirect_stdout(StringIO()):
                    rc = release.main([
                        'verify-extensions',
                        '--config', str(cfg_file),
                        '--previous', str(self.source),
                        '--envelope', str(envelope),
                        '--artifacts-dir', str(artifacts),
                        '--report', str(report_file),
                        '--test-only',
                    ])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(report_file.read_text('utf-8'))['offline_checks_passed'])

                # Tampering local ZIP fails verify_extensions
                tampered_dir = self.root / 'tampered_artifacts'
                tampered_dir.mkdir()
                for cid in release.EXTENSION_COMPONENT_IDS:
                    (tampered_dir / f'{cid}.zip').write_bytes((artifacts / f'{cid}.zip').read_bytes())
                (tampered_dir / 'bge_m3.zip').write_bytes(b'PK\x03\x04tampered')
                with self.assertRaisesRegex(ValueError, 'download_bytes|SHA256'):
                    release.verify_extensions(
                        cfg_no_files, self.source, envelope, artifacts_dir=tampered_dir, test_only=True
                    )

                # Standalone CLI invocation from outside repo root verifies _ensure_tool_source() sys.path fix
                cli_out = self.root / 'cli-ext-out'
                cli_cfg_file = self.root / 'cli-ext-cfg.json'
                cli_cfg_file.write_text(json.dumps({
                    **ext_cfg,
                    'components': {
                        cid: {
                            'version': '2.0.1',
                            'url': f'{base_url}/assets/{cid}.zip',
                            'sha256': packed[cid]['sha256'],
                            'download_bytes': packed[cid]['download_bytes'],
                            'install_bytes': packed[cid]['install_bytes'],
                        }
                        for cid in release.EXTENSION_COMPONENT_IDS
                    },
                }), 'utf-8')
                sub_env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
                sub_env.update({'PYTHONNOUSERSITE': '1', 'PYTHONUTF8': '1'})
                proc = subprocess.run(
                    [
                        sys.executable, '-B',
                        str(release.TOOL_SOURCE / 'desktop' / 'build_signed_update.py'),
                        '--kind', 'extensions-manifest',
                        '--source', str(self.source),
                        '--key', str(self.key_path),
                        '--output', str(cli_out),
                        '--config', str(cli_cfg_file),
                        '--test-only',
                    ],
                    cwd=str(self.root),
                    env=sub_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
                self.assertTrue((cli_out / 'extensions.json').is_file())

                cli_pack_zip = self.root / 'cli-packed-bge.zip'
                proc_pack = subprocess.run(
                    [
                        sys.executable, '-B',
                        str(release.TOOL_SOURCE / 'desktop' / 'build_signed_update.py'),
                        '--pack-component', 'bge_m3',
                        '--component-dir', str(dirs['bge_m3']),
                        '--output', str(cli_pack_zip),
                    ],
                    cwd=str(self.root),
                    env=sub_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(0, proc_pack.returncode, proc_pack.stderr + proc_pack.stdout)
                pack_json = json.loads(proc_pack.stdout)
                self.assertEqual(pack_json['sha256'], packed['bge_m3']['sha256'])

                # TRUE END-TO-END RUNTIME INTEROP: feed built ZIPs + signed extensions.json into ExtensionManager!
                pkg_root = self.root / 'installed_app' / '.jiedu'
                prog = pkg_root / 'program'
                control = pkg_root / 'control'
                (prog / 'knowledge_bridge').mkdir(parents=True)
                control.mkdir(parents=True)
                (pkg_root / 'package.json').write_text(json.dumps({
                    'format_version': 1,
                    'layout': 'jiedu-application-v1',
                    'program': 'program',
                    'control': 'control',
                    'python': 'runtime/python/python.exe',
                    'pythonw': 'runtime/python/pythonw.exe',
                }), 'utf-8')
                (prog / 'knowledge_bridge' / 'update-public-key.txt').write_text(
                    base64.b64encode(self.key.public_key().public_bytes_raw()).decode('ascii'), 'ascii'
                )
                (prog / 'knowledge_bridge' / 'update-channel.json').write_text(json.dumps({
                    'channel': 'preview',
                    'test_only': True,
                    'manifest_url': f'{base_url}/releases/update.json',
                    'extensions_manifest_url': f'{base_url}/releases/extensions.json',
                    'asset_hosts': ['127.0.0.1'],
                }), 'utf-8')

                proxy_clear = {k: '' for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')}
                with patch.dict(os.environ, proxy_clear, clear=False), \
                     patch('knowledge_bridge.extension_manager.semantic_runtime_available', return_value=True):
                    mgr = em.ExtensionManager(prog, local_data=control)
                    try:
                        refreshed = mgr.refresh_manifest(network_mode='direct')
                        self.assertEqual('verified', refreshed['manifest_state'], refreshed)

                        for ext_id in ('ocr', 'semantic'):
                            mgr.start_install(ext_id, network_mode='direct')
                            deadline = time.monotonic() + 20.0
                            st = mgr.status()
                            while time.monotonic() < deadline:
                                t = st.get('task') or {}
                                if t.get('state') in {'completed', 'failed', 'cancelled'}:
                                    break
                                time.sleep(0.05)
                                st = mgr.status()
                            self.assertEqual('completed', (st.get('task') or {}).get('state'), st)
                            ext_row = next(e for e in st['extensions'] if e['id'] == ext_id)
                            self.assertEqual('installed', ext_row['state'], ext_row)
                            self.assertTrue(ext_row['ready'], ext_row)
                            for comp in ext_row['components']:
                                self.assertEqual('downloaded', comp['origin'], comp)
                    finally:
                        mgr.close()
                        from knowledge_bridge.package_layout import unmount_semantic_runtime
                        unmount_semantic_runtime(prog)
            finally:
                server.shutdown()
                server.server_close()

    def test_extensions_audit_hardening_regressions(self):
        import sys
        from knowledge_bridge import local_ocr
        dirs, ocr_hashes = self._create_component_dirs()
        artifacts = self.root / 'hardening_artifacts'
        artifacts.mkdir()

        # P1-1: ensure_tool_source promotes TOOL_SOURCE to sys.path[0] even if present later
        orig_path = list(sys.path)
        try:
            sys.path[:] = [str(self.root), str(release.TOOL_SOURCE)]
            release.ensure_tool_source()
            self.assertEqual(Path(sys.path[0]).resolve(), release.TOOL_SOURCE)
        finally:
            sys.path[:] = orig_path

        # P1-2: inspect_extension_archive distinguishes site-packages files vs subdirs
        bad_sem_zip = artifacts / 'bad_sem.zip'
        with zipfile.ZipFile(bad_sem_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('site-packages/numpy', b'not-a-dir')
            zf.writestr('site-packages/lancedb/__init__.py', b'')
            zf.writestr('site-packages/torch.py/fake.txt', b'not-a-file')
            zf.writestr('site-packages/sentence_transformers/__init__.py', b'')
        with self.assertRaisesRegex(ValueError, 'numpy.*torch'):
            release.inspect_extension_archive('semantic_runtime', bad_sem_zip)

        with patch.dict(local_ocr.MODEL_HASHES, ocr_hashes, clear=True):
            bge_info = builder.pack_component('bge_m3', dirs['bge_m3'], artifacts / 'bge_m3.zip')
            ocr_info = builder.pack_component('ocr_runtime', dirs['ocr_runtime'], artifacts / 'ocr_runtime.zip')

            # P1-3: verify_extensions rejects prerelease version on stable channel
            stable_payload = json.dumps({
                'format': release.EXTENSIONS_MANIFEST_FORMAT,
                'version': '2.0.1-rc.1',
                'channel': 'stable',
                'test_only': True,
                'expires_at': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                'components': {
                    'bge_m3': {
                        'id': 'bge_m3', 'version': '2.0.1',
                        'url': 'https://updates.example/bge_m3.zip',
                        'sha256': bge_info['sha256'],
                        'download_bytes': bge_info['download_bytes'],
                        'install_bytes': bge_info['install_bytes'],
                    },
                },
            }, separators=(',', ':')).encode('utf-8')
            stable_env = self.root / 'stable-prerelease.json'
            stable_env.write_text(json.dumps({
                'payload': base64.b64encode(stable_payload).decode('ascii'),
                'signature': base64.b64encode(self.key.sign(stable_payload)).decode('ascii'),
            }), 'utf-8')
            stable_cfg = {
                'format': release.FORMAT, 'channel': 'stable', 'test_only': True,
                'manifest_url': 'https://updates.example/update.json',
                'asset_hosts': ['updates.example'],
                'installer_asset_url': 'https://updates.example/setup.exe',
            }
            with self.assertRaisesRegex(ValueError, 'prerelease'):
                release.verify_extensions(
                    stable_cfg, self.source, stable_env,
                    artifacts_dir=artifacts, test_only=True, allow_partial=True,
                )

            # P1-4: verify_extensions enforces component-set and version equality with EXTENSIONS_CONFIG_FORMAT
            bge_cfg = {
                'format': release.EXTENSIONS_CONFIG_FORMAT, 'version': '2.0.1',
                'channel': 'preview', 'test_only': True, 'asset_hosts': ['updates.example'],
                'components': {
                    'bge_m3': {
                        'version': '2.0.1',
                        'url': 'https://updates.example/bge_m3.zip',
                        'file': str(artifacts / 'bge_m3.zip'),
                    },
                },
            }
            bge_env = builder.build_extensions_manifest(
                self.source, self.key_path, self.root / 'p14-bge', bge_cfg, test_only=True, allow_partial=True
            )
            mismatch_comp_cfg = {
                **bge_cfg,
                'components': {
                    'ocr_runtime': {
                        'version': '2.0.1',
                        'url': 'https://updates.example/ocr_runtime.zip',
                        'file': str(artifacts / 'ocr_runtime.zip'),
                    },
                },
            }
            with self.assertRaisesRegex(ValueError, 'component set differs'):
                release.verify_extensions(
                    mismatch_comp_cfg, self.source, bge_env, test_only=True, allow_partial=True
                )
            mismatch_ver_cfg = {**bge_cfg, 'version': '9.9.9'}
            with self.assertRaisesRegex(ValueError, 'manifest version differs'):
                release.verify_extensions(
                    mismatch_ver_cfg, self.source, bge_env, test_only=True, allow_partial=True
                )
            mismatch_comp_ver_cfg = {
                **bge_cfg,
                'components': {'bge_m3': {**bge_cfg['components']['bge_m3'], 'version': '9.9.9'}},
            }
            with self.assertRaisesRegex(ValueError, 'component version differs'):
                release.verify_extensions(
                    mismatch_comp_ver_cfg, self.source, bge_env, test_only=True, allow_partial=True
                )

            # P1-5: Windows drive-relative filename (C:evil.zip) rejected in --artifacts-dir lookup
            drive_payload = json.dumps({
                'format': release.EXTENSIONS_MANIFEST_FORMAT,
                'version': '2.0.1', 'channel': 'preview', 'test_only': True,
                'expires_at': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                'components': {
                    'bge_m3': {
                        'id': 'bge_m3', 'version': '2.0.1',
                        'url': 'https://updates.example/C:evil.zip',
                        'sha256': bge_info['sha256'],
                        'download_bytes': bge_info['download_bytes'],
                        'install_bytes': bge_info['install_bytes'],
                    },
                },
            }, separators=(',', ':')).encode('utf-8')
            drive_env = self.root / 'drive-escape.json'
            drive_env.write_text(json.dumps({
                'payload': base64.b64encode(drive_payload).decode('ascii'),
                'signature': base64.b64encode(self.key.sign(drive_payload)).decode('ascii'),
            }), 'utf-8')
            preview_cfg = {**stable_cfg, 'channel': 'preview'}
            with self.assertRaisesRegex(ValueError, 'derive artifact filename'):
                release.verify_extensions(
                    preview_cfg, self.source, drive_env,
                    artifacts_dir=artifacts, test_only=True, allow_partial=True,
                )

            # P2-5: Non-string file or bool download_bytes raises ValueError (not TypeError)
            bad_file_cfg = {
                **bge_cfg,
                'components': {'bge_m3': {**bge_cfg['components']['bge_m3'], 'file': 123}},
            }
            with self.assertRaisesRegex(ValueError, 'nonempty string'):
                builder.build_extensions_manifest(
                    self.source, self.key_path, self.root / 'p25-file', bad_file_cfg, test_only=True, allow_partial=True
                )
            bad_bool_cfg = {
                **bge_cfg,
                'components': {'bge_m3': {**bge_cfg['components']['bge_m3'], 'download_bytes': True}},
            }
            with self.assertRaisesRegex(ValueError, 'download_bytes'):
                builder.build_extensions_manifest(
                    self.source, self.key_path, self.root / 'p25-bool', bad_bool_cfg, test_only=True, allow_partial=True
                )


if __name__ == '__main__':
    unittest.main()
