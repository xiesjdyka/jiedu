"""Build a reviewed allowlisted program update; never upload or publish.

Runtime inventories and native inputs must match the previous installation.
Keep signing keys and output outside the source tree. Component changes need a
complete installer, even when requirements.lock.txt has not changed.
"""
import argparse
import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import zipfile

if __package__:
    from . import update_release as release
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import update_release as release


def _ensure_tool_source():
    return release.ensure_tool_source()


def build(source, previous, key_path, output, url, hosts, notes='', *,
          runtime_manifest=None, previous_runtime_manifest=None, expires_days=30,
          test_only=False, native_exe=None, previous_native_exe=None):
    source, previous, key_path, output = [Path(p).resolve() for p in
                                         (source, previous, key_path, output)]
    if key_path.is_relative_to(source) or key_path.is_relative_to(output):
        raise ValueError('Signing key must be outside source and release output')
    if output.is_relative_to(source):
        raise ValueError('Release output must be outside source')
    release.public_release_url(url, test_only=test_only)
    hosts = release.validate_hosts(hosts, test_only=test_only)
    from urllib.parse import urlsplit
    if urlsplit(url).hostname not in hosts:
        raise ValueError('Asset hostname must be explicitly pinned')
    if not 1 <= expires_days <= 365:
        raise ValueError('Channel expiry must be between 1 and 365 days')
    target = release.program_version(source)
    from packaging.version import Version
    if Version(target) <= Version(release.program_version(previous)):
        raise ValueError('Version must increase')
    if (source / 'requirements.lock.txt').read_bytes() != (previous / 'requirements.lock.txt').read_bytes():
        raise ValueError('Dependencies changed: build a full installer')
    src_core_lock = source / 'requirements-core.lock.txt'
    prev_core_lock = previous / 'requirements-core.lock.txt'
    src_core_bytes = src_core_lock.read_bytes() if src_core_lock.is_file() else None
    prev_core_bytes = prev_core_lock.read_bytes() if prev_core_lock.is_file() else None
    if src_core_bytes != prev_core_bytes:
        raise ValueError('Core dependencies changed: build a full installer')
    native = release.native_inventory(source)
    if native != release.native_inventory(previous):
        raise ValueError('Native build inputs changed: build a full installer')
    if not runtime_manifest or not previous_runtime_manifest:
        raise ValueError('Both packaged-runtime inventories are required; otherwise use a full installer')
    runtime = release.runtime_inventory(runtime_manifest)
    if runtime != release.runtime_inventory(previous_runtime_manifest):
        raise ValueError('Packaged runtime changed: build a full installer')
    if not native_exe or not previous_native_exe:
        raise ValueError('Both native EXE files are required; otherwise use a full installer')
    native_exe, previous_native_exe = Path(native_exe), Path(previous_native_exe)
    if not native_exe.is_file() or not previous_native_exe.is_file():
        raise ValueError('Native EXE file is missing; use a full installer')
    shell = {'sha256': release.file_digest(native_exe), 'bytes': native_exe.stat().st_size}
    previous_shell = {'sha256': release.file_digest(previous_native_exe),
                      'bytes': previous_native_exe.stat().st_size}
    if shell != previous_shell:
        raise ValueError('Native EXE bytes changed: build a full installer')
    public_key = release.trust_key(previous)
    if test_only and public_key == release.trust_key(release.TOOL_SOURCE):
        raise ValueError('Test-only release must use a synthetic key, not the shipping trust key')
    if release.trust_key(source) != public_key:
        raise ValueError('Trust key changed: use a full installer and explicit key migration')
    inspect_package, safe_member, max_bytes = release.package_validators()
    files = {}
    for name in release.public_source_members(source):
        if safe_member(name) and not name.startswith('desktop/'):
            files[name] = (source / name).read_bytes()
    required_files = {'VERSION', 'pyproject.toml', 'requirements.lock.txt'}
    if src_core_bytes is not None:
        required_files.add('requirements-core.lock.txt')
    if not required_files.issubset(files):
        raise ValueError('Public allowlist must include VERSION, pyproject.toml and required lock files')
    if sum(map(len, files.values())) > max_bytes - 256 * 1024:
        raise ValueError('Program update exceeds the size limit including metadata')
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('Expected Ed25519 signing key')
    if key.public_key().public_bytes_raw() != public_key:
        raise ValueError('Signing key does not match installed trust key')
    manifest = json.dumps({
        'format': 'jiedu-program-update-v1', 'version': target, 'test_only': test_only,
        'files': {n: hashlib.sha256(v).hexdigest() for n, v in files.items()},
        'compatibility': {
            'native_inputs_sha256': release.inventory_digest(native),
            'packaged_runtime_sha256': release.inventory_digest(runtime),
            'native_exe_sha256': shell['sha256'], 'native_exe_bytes': shell['bytes'],
            'scope': 'program-only; native shell and packaged runtime unchanged',
        },
    }, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    output.mkdir(parents=True, exist_ok=True)
    package = output / ('jiedu-' + target + '.jiedu')
    channel = output / 'channel.json'
    if package.exists() or channel.exists():
        raise ValueError('Release artifacts already exist; use a new empty output directory')
    try:
        with zipfile.ZipFile(package, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', manifest)
            archive.writestr('signature.txt', base64.b64encode(key.sign(manifest)))
            for name, raw in files.items():
                archive.writestr('program/' + name, raw)
        inspect_package(package, previous)
        record = {
            'format': 'jiedu-update-channel-v1', 'version': target, 'url': url,
            'test_only': test_only,
            'sha256': release.file_digest(package), 'size': package.stat().st_size,
            'expires_at': (datetime.now(timezone.utc) + timedelta(days=expires_days)).isoformat(),
            'notes': notes,
        }
        payload = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        with channel.open('x', encoding='utf-8') as stream:
            json.dump({'payload': base64.b64encode(payload).decode('ascii'),
                       'signature': base64.b64encode(key.sign(payload)).decode('ascii')},
                      stream, indent=2)
    except BaseException:
        package.unlink(missing_ok=True)
        channel.unlink(missing_ok=True)
        raise
    return package


def build_installer(source, installer, key_path, output, config, notes='', *,
                    expires_days=30, test_only=False):
    """Sign the full installer channel after version/hash/host preflight.

    The installer is not executed, copied or represented as Authenticode-signed.
    Installed clients still require their existing trust key to match this key.
    """
    source, installer, key_path, output = map(lambda p: Path(p).resolve(),
                                             (source, installer, key_path, output))
    if (key_path.is_relative_to(source) or key_path.is_relative_to(output)
            or output.is_relative_to(source)):
        raise ValueError('Signing key and output must be separate from source and each other')
    config = release.validate_config(config, asset='installer', test_only=test_only)
    if not 1 <= expires_days <= 365:
        raise ValueError('Channel expiry must be between 1 and 365 days')
    target = release.program_version(source)
    from packaging.version import Version
    if config.get('channel') == 'stable' and Version(target).is_prerelease:
        raise ValueError('Stable channel cannot publish a prerelease version')
    report = release.installer_checklist(installer, target, release.file_digest(installer),
                                         config=config, test_only=test_only)
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey) or key.public_key().public_bytes_raw() != release.trust_key(source):
        raise ValueError('Signing key does not match the reviewed source trust key')
    if test_only and release.trust_key(source) == release.trust_key(release.TOOL_SOURCE):
        raise ValueError('Test-only release requires a synthetic trust key')
    _ensure_tool_source()
    from knowledge_bridge.full_installer_update import MAX_INSTALLER_BYTES
    if not 0 < installer.stat().st_size <= MAX_INSTALLER_BYTES:
        raise ValueError('Full installer exceeds the client size limit')
    record = {'format': 'jiedu-update-channel-v1', 'kind': 'complete-installer',
              'version': target, 'url': config['installer_asset_url'],
              'installer_name': installer.name, 'size': installer.stat().st_size,
              'sha256': report['installer_sha256'], 'test_only': test_only,
              'expires_at': (datetime.now(timezone.utc) + timedelta(days=expires_days)).isoformat(),
              'notes': notes}
    payload = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    output.mkdir(parents=True, exist_ok=True)
    path = output / 'update.json'
    with path.open('x', encoding='utf-8') as stream:
        json.dump({'payload': base64.b64encode(payload).decode('ascii'),
                   'signature': base64.b64encode(key.sign(payload)).decode('ascii')}, stream, indent=2)
    return path


def _validate_component_member_path(rel_posix):
    from knowledge_bridge.extension_manager import (
        INSTALLED_MARKER,
        PENDING_REMOVE_MARKER,
        _FORBIDDEN_WIN_CHARS,
        _WINDOWS_RESERVED_NAMES,
    )
    if not rel_posix or '\\' in rel_posix or ':' in rel_posix or rel_posix.startswith('/'):
        raise ValueError(f'Unsafe component member path: {rel_posix}')
    if any(ord(c) < 32 or ord(c) == 0x7F for c in rel_posix):
        raise ValueError(f'Control character in component member path: {rel_posix}')
    parts = PurePosixPath(rel_posix).parts
    if not parts:
        raise ValueError('Empty component member path')
    for part in parts:
        if not part or part in {'.', '..'}:
            raise ValueError(f'Illegal path segment in component member: {rel_posix}')
        if part.rstrip(' .') != part:
            raise ValueError(f'Trailing space or dot in component member: {rel_posix}')
        if any(c in _FORBIDDEN_WIN_CHARS for c in part):
            raise ValueError(f'Forbidden Windows character in component member: {rel_posix}')
        base_name = part.split('.', 1)[0].rstrip(' ').upper()
        if base_name in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f'Windows reserved name in component member: {rel_posix}')
    if len(parts) == 1 and parts[0].casefold() in {PENDING_REMOVE_MARKER, INSTALLED_MARKER}:
        raise ValueError(f'Forbidden top-level control marker in component directory: {rel_posix}')
    return PurePosixPath(rel_posix)


def pack_component(component_id, component_dir, output_zip):
    """Deterministically pack and verify an optional extension component ZIP."""
    if component_id not in release.EXTENSION_COMPONENT_IDS:
        raise ValueError('Unknown extension component: ' + str(component_id))
    _ensure_tool_source()
    from knowledge_bridge.extension_manager import (
        MAX_ARCHIVE_FILES,
        MAX_ARCHIVE_UNCOMPRESSED_BYTES,
        _verify_component_dir,
    )
    from knowledge_bridge.package_layout import _is_link_or_junction

    raw_src = Path(component_dir)
    if _is_link_or_junction(raw_src) or not raw_src.is_dir():
        raise ValueError(f'Component directory is missing or linked: {component_dir}')
    src_dir = raw_src.resolve()
    if _is_link_or_junction(src_dir):
        raise ValueError(f'Component directory is linked: {component_dir}')
    raw_out = Path(output_zip)
    if _is_link_or_junction(raw_out):
        raise ValueError(f'Output archive path cannot be a symlink or junction: {output_zip}')
    out_path = raw_out.resolve()
    if out_path == src_dir or out_path.is_relative_to(src_dir):
        raise ValueError('Output archive must be outside the component directory')
    if out_path.exists():
        raise ValueError('Output archive already exists; choose a new path')

    # Verify component directory layout, tree links, and OCR ONNX hashes before packing.
    _verify_component_dir(component_id, src_dir, verify_ocr_hashes=True, check_tree_links=True)

    seen_casefold = {}
    members = []
    total_bytes = 0
    for cur_root, dirs, files in os.walk(src_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        dirs.sort()
        files.sort()
        for dname in dirs:
            dpath = cur_path / dname
            if _is_link_or_junction(dpath):
                raise ValueError(f'Symlink or junction directory forbidden in component: {dpath}')
            rel_posix = dpath.relative_to(src_dir).as_posix()
            rel = _validate_component_member_path(rel_posix)
            cf = rel_posix.casefold()
            if cf in seen_casefold:
                raise ValueError(f'Case collision in component directory: {rel_posix}')
            cur = rel.parent
            while cur.parts:
                anc_cf = cur.as_posix().casefold()
                if anc_cf in seen_casefold and not seen_casefold[anc_cf]:
                    raise ValueError(f'File/directory prefix collision in component: {rel_posix}')
                cur = cur.parent
            seen_casefold[cf] = True
        for fname in files:
            fpath = cur_path / fname
            if _is_link_or_junction(fpath) or not fpath.is_file():
                raise ValueError(f'Symlink, junction or non-regular file forbidden in component: {fpath}')
            rel_posix = fpath.relative_to(src_dir).as_posix()
            rel = _validate_component_member_path(rel_posix)
            cf = rel_posix.casefold()
            if cf in seen_casefold:
                raise ValueError(f'Case collision in component directory: {rel_posix}')
            cur = rel.parent
            while cur.parts:
                anc_cf = cur.as_posix().casefold()
                if anc_cf in seen_casefold and not seen_casefold[anc_cf]:
                    raise ValueError(f'File/directory prefix collision in component: {rel_posix}')
                cur = cur.parent
            seen_casefold[cf] = False
            fsize = fpath.lstat().st_size
            total_bytes += fsize
            if total_bytes > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise ValueError('Component uncompressed size exceeds 6 GiB limit')
            members.append((rel_posix, fpath, fsize))
            if len(members) > MAX_ARCHIVE_FILES:
                raise ValueError(f'Component file count exceeds {MAX_ARCHIVE_FILES}')

    if not members or total_bytes <= 0:
        raise ValueError('Component directory contains no packable files')
    members.sort(key=lambda item: item[0])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with zipfile.ZipFile(out_path, 'x', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            created = True
            for rel_posix, fpath, fsize in members:
                zi = zipfile.ZipInfo(rel_posix, date_time=(2026, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.create_system = 3
                zi.external_attr = (stat.S_IFREG | 0o644) << 16
                with fpath.open('rb') as src, zf.open(zi, 'w', force_zip64=(fsize >= zipfile.ZIP64_LIMIT)) as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
        checked = release.inspect_extension_archive(
            component_id,
            out_path,
            expected_install_bytes=total_bytes,
        )
    except BaseException:
        if created:
            out_path.unlink(missing_ok=True)
        raise
    return {
        'component_id': component_id,
        'output': str(out_path),
        'sha256': checked['sha256'],
        'download_bytes': checked['download_bytes'],
        'install_bytes': checked['install_bytes'],
        'files': checked['files'],
    }


def build_extensions_manifest(source, key_path, output, config, *,
                              expires_days=30, test_only=False, allow_partial=False):
    """Sign jiedu-extensions-manifest-v1 envelope and verify it offline."""
    _ensure_tool_source()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from packaging.version import InvalidVersion, Version
    from knowledge_bridge.extension_manager import (
        MANIFEST_MAX_BYTES,
        MAX_COMPONENT_DOWNLOAD_BYTES,
        MAX_COMPONENT_INSTALL_BYTES,
    )
    from knowledge_bridge.online_update import verify_signed_envelope

    source, key_path, output = map(lambda p: Path(p).resolve(), (source, key_path, output))
    if (key_path.is_relative_to(source) or key_path.is_relative_to(output)
            or output.is_relative_to(source)):
        raise ValueError('Signing key and output must be separate from source and each other')
    if not 1 <= expires_days <= 365:
        raise ValueError('Channel expiry must be between 1 and 365 days')

    validated = release.validate_extensions_config(config, test_only=test_only, allow_partial=allow_partial)
    target = str(validated.get('version') or release.program_version(source)).strip()
    try:
        parsed_target = Version(target)
    except InvalidVersion:
        raise ValueError('Invalid extensions release version: ' + target) from None
    if validated['channel'] == 'stable' and parsed_target.is_prerelease:
        raise ValueError('Stable channel cannot publish a prerelease version')

    public_key = release.trust_key(source)
    if test_only and public_key == release.trust_key(release.TOOL_SOURCE):
        raise ValueError('Test-only release requires a synthetic trust key')
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey) or key.public_key().public_bytes_raw() != public_key:
        raise ValueError('Signing key does not match the reviewed source trust key')

    components = {}
    for cid in release.EXTENSION_COMPONENT_IDS:
        if cid not in validated['components']:
            continue
        item = validated['components'][cid]
        raw_file = item.get('file')
        if raw_file is not None:
            if not isinstance(raw_file, str) or not raw_file.strip():
                raise ValueError(f'Explicit file path must be a nonempty string for component {cid}')
            exp_sha = item.get('sha256')
            if exp_sha is not None and (not isinstance(exp_sha, str) or not re.fullmatch('[0-9a-f]{64}', exp_sha)):
                raise ValueError(f'Invalid expected sha256 for component {cid}')
            exp_dl = item.get('download_bytes')
            if exp_dl is not None and (type(exp_dl) is not int or not (0 < exp_dl <= MAX_COMPONENT_DOWNLOAD_BYTES)):
                raise ValueError(f'Invalid expected download_bytes for component {cid}')
            exp_inst = item.get('install_bytes')
            if exp_inst is not None and (type(exp_inst) is not int or not (0 < exp_inst <= MAX_COMPONENT_INSTALL_BYTES)):
                raise ValueError(f'Invalid expected install_bytes for component {cid}')
            checked = release.inspect_extension_archive(
                cid,
                raw_file,
                expected_sha256=exp_sha,
                expected_download_bytes=exp_dl,
                expected_install_bytes=exp_inst,
            )
            sha256 = checked['sha256']
            dl_bytes = checked['download_bytes']
            inst_bytes = checked['install_bytes']
        else:
            sha256 = item.get('sha256')
            dl_bytes = item.get('download_bytes')
            inst_bytes = item.get('install_bytes')
            if not isinstance(sha256, str) or not re.fullmatch('[0-9a-f]{64}', sha256):
                raise ValueError(f'Explicit valid sha256 is required for component {cid}')
            if type(dl_bytes) is not int or not (0 < dl_bytes <= MAX_COMPONENT_DOWNLOAD_BYTES):
                raise ValueError(f'Explicit valid download_bytes is required for component {cid}')
            if type(inst_bytes) is not int or not (0 < inst_bytes <= MAX_COMPONENT_INSTALL_BYTES):
                raise ValueError(f'Explicit valid install_bytes is required for component {cid}')
        components[cid] = {
            'id': cid,
            'version': item['version'],
            'url': item['url'],
            'sha256': sha256,
            'download_bytes': dl_bytes,
            'install_bytes': inst_bytes,
        }

    record = {
        'format': release.EXTENSIONS_MANIFEST_FORMAT,
        'version': target,
        'channel': validated['channel'],
        'test_only': test_only,
        'expires_at': (datetime.now(timezone.utc) + timedelta(days=expires_days)).isoformat(),
        'components': components,
    }
    payload = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    envelope_body = json.dumps(
        {'payload': base64.b64encode(payload).decode('ascii'),
         'signature': base64.b64encode(key.sign(payload)).decode('ascii')},
        indent=2,
    ).encode('utf-8')
    if len(envelope_body) > MANIFEST_MAX_BYTES:
        raise ValueError('Signed extensions manifest envelope exceeds 128 KiB limit')

    output.mkdir(parents=True, exist_ok=True)
    path = output / 'extensions.json'
    if path.exists():
        raise ValueError('Release artifact already exists; use a new empty output directory')
    created = False
    try:
        with path.open('xb') as stream:
            created = True
            stream.write(envelope_body)
        verify_signed_envelope(
            source,
            path.read_bytes(),
            expected_format=release.EXTENSIONS_MANIFEST_FORMAT,
            max_bytes=MANIFEST_MAX_BYTES,
        )
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=['program-only', 'complete-installer', 'extensions-manifest'],
                        default='program-only')
    parser.add_argument('--pack-component', choices=list(release.EXTENSION_COMPONENT_IDS))
    parser.add_argument('--component-dir')
    parser.add_argument('--source')
    parser.add_argument('--key')
    parser.add_argument('--output', required=True)
    for name in ['previous', 'url',
                 'runtime-manifest', 'previous-runtime-manifest',
                 'native-exe', 'previous-native-exe']:
        parser.add_argument('--' + name)
    parser.add_argument('--host', action='append')
    parser.add_argument('--installer')
    parser.add_argument('--config')
    parser.add_argument('--notes', default='')
    parser.add_argument('--expires-days', type=int, default=30)
    parser.add_argument('--test-only', action='store_true')
    parser.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args()
    try:
        if args.pack_component:
            if not args.component_dir:
                raise ValueError('Packing an extension component requires --component-dir')
            print(json.dumps(pack_component(args.pack_component, args.component_dir, args.output),
                             ensure_ascii=False, indent=2))
            sys.exit(0)
        if not args.source or not args.key:
            raise ValueError('Signed release output requires --source and --key')
        if args.kind == 'extensions-manifest':
            if not args.config:
                raise ValueError('Extensions manifest signing requires --config')
            print(build_extensions_manifest(
                args.source, args.key, args.output,
                json.loads(Path(args.config).read_text('utf-8-sig')),
                expires_days=args.expires_days,
                test_only=args.test_only,
                allow_partial=args.allow_partial,
            ))
            sys.exit(0)
        if args.kind == 'complete-installer':
            if not args.installer or not args.config:
                raise ValueError('Full installer signing requires --installer and --config')
            print(build_installer(args.source, args.installer, args.key, args.output,
                                  json.loads(Path(args.config).read_text('utf-8-sig')),
                                  args.notes, expires_days=args.expires_days, test_only=args.test_only))
            sys.exit(0)
        if not args.previous or not args.url or not args.host:
            raise ValueError('Program update requires --previous, --url and --host')
        print(build(args.source, args.previous, args.key, args.output,
                    args.url, args.host, args.notes,
                    runtime_manifest=args.runtime_manifest,
                    previous_runtime_manifest=args.previous_runtime_manifest,
                    expires_days=args.expires_days, test_only=args.test_only,
                    native_exe=args.native_exe, previous_native_exe=args.previous_native_exe))
    except (ValueError, OSError) as error:
        parser.exit(2, str(error) + '\n')
