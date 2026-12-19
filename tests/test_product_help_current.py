"""Synthetic freshness checks for public product help; no user data is read."""
import ast
import hashlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import product_help

_PRIVATE_TERM_SALT = b'jiedu-public-guard-v1:'
# Irreversible salted SHA-256 digests of retired private identifiers; zero plaintext retained.
_PRIVATE_TERM_DIGESTS = frozenset({
    '14ba4bf7bc69d97e8d06a0cb1051559960a2119e9123ec592ad5d0c0b6577195',
    '63492cf9c39bc9390bbd86d75d17aa34d890819b897f9ec845b5202145e50d8c',
    '744880e36ece1ea6c1ff10c125c5a66585ae5ea8b3cded258cde7a1ca0f65aef',
    '90d5969bb90ae7664556c88f81bf06e2d52958671b5840fe74e70ad3d9d24faf',
    'a04e1831885954e18e0ed59dce88a3f11e139538cd662fa5aeb4dbd9b1842699',
    'fc2618c311c53f0365521aa8497afbfe4b0f21d9a095c7ffb4a5c2f5098141e7',
})
_TOKEN_RE = re.compile(r'[A-Za-z0-9\u4e00-\u9fff]{2,}')
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_ASCII_CJK_SPACE_RE = re.compile(r'(?<=[A-Za-z0-9])\s+(?=[\u4e00-\u9fff])')
_PUBLIC_SCAN_SUFFIXES = frozenset({'.py', '.json', '.ps1', '.md', '.txt', '.js', '.html', '.css'})


def _scan_salted_digests(
    root: Path,
    scan_dirs: tuple[str, ...],
    salt: bytes,
    digests: frozenset[str],
    sizes: tuple[int, ...] = (2, 4, 5),
) -> list[tuple[str, str]]:
    seen_clean: set[str] = set()
    hits: list[tuple[str, str]] = []
    for dirname in scan_dirs:
        base = root / dirname
        if not base.exists():
            continue
        for path in sorted(base.rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            if path.suffix.lower() not in _PUBLIC_SCAN_SUFFIXES:
                continue
            text = path.read_text(encoding='utf-8', errors='ignore')
            if not _CJK_RE.search(text):
                continue
            normalized = _ASCII_CJK_SPACE_RE.sub('', text)
            for token in set(_TOKEN_RE.findall(normalized)):
                if not _CJK_RE.search(token):
                    continue
                folded = token.casefold()
                length = len(folded)
                for size in sizes:
                    if length < size:
                        continue
                    for idx in range(length - size + 1):
                        gram = folded[idx:idx + size]
                        if gram in seen_clean or not _CJK_RE.search(gram):
                            continue
                        digest = hashlib.sha256(salt + gram.encode('utf-8')).hexdigest()
                        if digest in digests:
                            hits.append((path.relative_to(root).as_posix(), digest[:12]))
                        else:
                            seen_clean.add(gram)
    return hits


class ProductHelpCurrentTests(unittest.TestCase):
    def test_changed_evidence_never_blanks_prose_and_marks_drift_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / 'implementation.py'
            evidence.write_text('old\n', encoding='utf-8')
            payload = {
                'schema_version': 2,
                'release_version': '1.2.28',
                'groups': [{'id': 'workspace', 'title': '管理知识库', 'note': '更新'}],
                'topics': [{
                    'id': 'software_update', 'title': '更新', 'status': 'implemented',
                    'summary': '摘要：安装包与签名更新流程', 'usage': '设置页检查更新',
                    'details': '详情：核对签名与文件哈希', 'limits': '边界：需联网校验',
                    'verification': '核对：以本机状态为准', 'keywords': ['更新'],
                    'display': {
                        'title': '安装与检查更新', 'what': '安装包与更新说明',
                        'how': '设置检查更新', 'note': '以实际为准',
                        'group': 'workspace', 'route': {'page': 'protection', 'label': '打开设置'},
                    },
                    'evidence': [{'path': 'implementation.py',
                                  'sha256': hashlib.sha256(b'old\n').hexdigest()}],
                }],
            }
            data_path = root / 'product_capabilities.json'
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with patch.object(product_help, 'ROOT', root), patch.object(product_help, 'DATA_PATH', data_path):
                fresh = product_help.catalog()
                self.assertEqual(fresh['topics'][0]['evidence_state'], 'current')
                self.assertFalse(fresh['topics'][0]['needs_recheck'])
                fresh_version = fresh['version']

                # Adding a single comment line marks drift without blanking prose or changing prose version.
                evidence.write_text('old\n# comment\n', encoding='utf-8')
                drifted = product_help.catalog()
                topic = drifted['topics'][0]
                self.assertEqual(topic['evidence_state'], 'drifted')
                self.assertTrue(topic['needs_recheck'])
                self.assertEqual(topic['status'], 'implemented')
                self.assertEqual(topic['status_label'], '已实现')
                self.assertIn('安装包与签名更新流程', topic['summary'])
                self.assertIn('核对签名与文件哈希', topic['details'])
                self.assertEqual(drifted['version'], fresh_version)

                sources, _ = product_help.model_sources('界渡更新', ['software_update'])
                combined = '\n'.join(source['content'] for source in sources)
                self.assertIn('安装包与签名更新流程', combined)
                self.assertIn('核对签名与文件哈希', combined)
                self.assertIn('说明按 1.2.28 编写，实现文件此后有变动，实时状态请用工具核对', combined)

                slim_one = product_help.model_catalog('software_update')
                self.assertNotIn('evidence', slim_one['topic'])
                self.assertEqual(slim_one['topic']['evidence_state'], 'drifted')
                self.assertIn('1.2.28', slim_one['topic']['notice'])

                # Missing evidence file marks missing while still preserving prose.
                evidence.unlink()
                missing_topic = product_help.catalog()['topics'][0]
                self.assertEqual(missing_topic['evidence_state'], 'missing')
                self.assertTrue(missing_topic['needs_recheck'])
                self.assertIn('安装包与签名更新流程', missing_topic['summary'])

    def test_current_public_release_and_connect_help_prose(self):
        raw = product_help.DATA_PATH.read_text(encoding='utf-8')
        data = json.loads(raw)
        topics = {topic['id']: topic for topic in data['topics']}
        current_version = (Path(__file__).resolve().parents[1] / 'VERSION').read_text(encoding='ascii').strip()
        self.assertEqual(current_version, data.get('release_version'))
        self.assertNotIn('1.1.8', raw)
        update = topics['software_update']
        self.assertIn(current_version, update['summary'])
        self.assertIn('已公开发布', update['summary'])
        self.assertIn('下载并校验 OCR 和语义向量资源', update['details'])
        self.assertIn('不附带管家生成模型', update['details'])
        self.assertIn('不代表', update['limits'])
        sources = topics['sources']
        self.assertIn('DSH 与 Claude', sources['details'])
        self.assertIn('助手最终答复', sources['details'])
        self.assertIn('Claude Desktop 安装', sources['details'])
        self.assertIn('retry', sources['details'])
        self.assertIn('主人确认', topics['butler']['summary'])
        self.assertIn('云端普通聊天', sources['limits'])
        self.assertIn('本机 ChatGPT 工作/Codex', sources['limits'])
        self.assertIn('knowledge_organize', topics['access']['details'])
        self.assertIn('knowledge_organize', topics['wiki']['usage'])
        self.assertIn('user 原话', topics['candidates']['details'])

    def test_catalog_v2_schema_groups_28_displays_routes_and_strict_cli(self):
        cat = product_help.catalog()
        self.assertEqual(2, cat.get('schema_version'))
        groups = cat.get('groups')
        self.assertIsInstance(groups, list)
        self.assertEqual(5, len(groups))
        group_ids = {g['id'] for g in groups}
        self.assertEqual({'read', 'archive', 'organize', 'ai', 'workspace'}, group_ids)
        for g in groups:
            self.assertTrue(g.get('title'))
            self.assertTrue(g.get('note'))

        topics = cat.get('topics', [])
        self.assertEqual(28, len(topics))

        repo_root = Path(__file__).resolve().parents[1]
        index_html = (repo_root / 'static' / 'index.html').read_text(encoding='utf-8')
        app_js = (repo_root / 'static' / 'app.js').read_text(encoding='utf-8')
        valid_pages = set(re.findall(r'<section\s+id="([^"]+)"\s+class="page\b', index_html))
        if "workspace.id='workspace'" in app_js and "workspace.className='page'" in app_js:
            valid_pages.add('workspace')

        used_pages = set()
        for topic in topics:
            self.assertIn(topic['evidence_state'], {'current', 'drifted', 'missing'})
            self.assertEqual(topic['needs_recheck'], topic['evidence_state'] != 'current')
            self.assertIn(topic['status'], product_help.LABELS)
            self.assertTrue(topic['summary'])
            display = topic.get('display')
            self.assertIsInstance(display, dict, f"Missing display for topic {topic['id']}")
            self.assertTrue(display.get('title'))
            self.assertTrue(display.get('what'))
            self.assertTrue(display.get('how'))
            self.assertIn('note', display)
            self.assertIn(display.get('group'), group_ids, f"Invalid group on {topic['id']}")
            route = display.get('route')
            self.assertIsInstance(route, dict, f"Missing route on {topic['id']}")
            self.assertIn(route.get('page'), valid_pages, f"Invalid route page on {topic['id']}: {route}")
            self.assertTrue(route.get('label'))
            used_pages.add(route['page'])
        self.assertEqual(11, len(used_pages))

        # Isolated CLI verification for --check (0/1) and strict --refresh-hashes (--topic + --reviewed-at).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            f1 = root / 'a.py'
            f2 = root / 'b.py'
            f1.write_bytes(b'a = 1\n')
            f2.write_bytes(b'b = 1\n')
            payload = {
                'schema_version': 2,
                'release_version': '1.2.28',
                'groups': [{'id': 'read', 'title': '读取', 'note': '说明'}],
                'topics': [
                    {
                        'id': 't1', 'title': '主题一', 'status': 'implemented',
                        'summary': 's1', 'usage': 'u1', 'details': 'd1', 'limits': 'l1',
                        'verification': 'v1', 'keywords': ['k1'],
                        'evidence': [{'path': 'a.py', 'sha256': hashlib.sha256(b'a = 1\n').hexdigest()}],
                    },
                    {
                        'id': 't2', 'title': '主题二', 'status': 'implemented',
                        'summary': 's2', 'usage': 'u2', 'details': 'd2', 'limits': 'l2',
                        'verification': 'v2', 'keywords': ['k2'],
                        'evidence': [{'path': 'b.py', 'sha256': hashlib.sha256(b'b = 1\n').hexdigest()}],
                    },
                ],
            }
            data_path = root / 'product_capabilities.json'
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with patch.object(product_help, 'ROOT', root), patch.object(product_help, 'DATA_PATH', data_path):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(0, product_help.main(['--check']))
                f1.write_bytes(b'a = 1\n# changed\n')
                f2.write_bytes(b'b = 2\n')
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(1, product_help.main(['--check']))
                # --refresh-hashes without --topic / --reviewed-at must fail non-zero.
                for bad_argv in (
                    ['--refresh-hashes'],
                    ['--refresh-hashes', '--topic', 't1'],
                    ['--refresh-hashes', '--reviewed-at', '2026-12-19'],
                    ['--refresh-hashes', '--topic', 't1', '--reviewed-at', 'not-a-date'],
                    ['--refresh-hashes', '--topic', 'unknown_id', '--reviewed-at', '2026-12-19'],
                ):
                    with self.subTest(argv=bad_argv), self.assertRaises(SystemExit) as exited:
                        product_help.main(bad_argv)
                    self.assertNotEqual(0, exited.exception.code)
                # Refreshing ONLY t1 leaves t2 stale.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(0, product_help.main(['--refresh-hashes', '--topic', 't1', '--reviewed-at', '2026-12-19']))
                stale_after = product_help.check_stale_topics(data_path=data_path, root=root)
                self.assertEqual(['t2'], [item['id'] for item in stale_after])

    def test_crlf_and_lf_evidence_produce_identical_hash_and_atomic_lf_refresh(self):
        from knowledge_bridge import durable_state
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lf_file = root / 'sample_lf.py'
            crlf_file = root / 'sample_crlf.py'
            lf_bytes = b'line1 = "hello"\nline2 = "world"\n'
            crlf_bytes = b'line1 = "hello"\r\nline2 = "world"\r\n'
            lf_file.write_bytes(lf_bytes)
            crlf_file.write_bytes(crlf_bytes)

            lf_digest = product_help._evidence_sha256(lf_file)
            crlf_digest = product_help._evidence_sha256(crlf_file)
            self.assertEqual(lf_digest, crlf_digest)
            self.assertEqual(hashlib.sha256(lf_bytes).hexdigest(), crlf_digest)

            payload = {'topics': [{
                'id': 'sample_topic', 'title': '示例主题', 'status': 'implemented',
                'summary': '说明', 'usage': '用法', 'details': '详情',
                'limits': '边界', 'verification': '核对', 'keywords': ['示例'],
                'evidence': [{'path': 'sample_crlf.py', 'sha256': lf_digest}],
            }]}
            data_path = root / 'product_capabilities.json'
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with patch.object(product_help, 'ROOT', root), patch.object(product_help, 'DATA_PATH', data_path):
                self.assertFalse(product_help.catalog()['topics'][0]['needs_recheck'])
                self.assertEqual([], product_help.check_stale_topics())

            crlf_file.write_bytes(b'line1 = "changed"\r\nline2 = "world"\r\n')
            with patch.object(durable_state, 'replace_bytes', wraps=durable_state.replace_bytes) as spy_replace:
                summary = product_help.refresh_evidence_hashes(
                    data_path=data_path, root=root, topics=['sample_topic'], reviewed_at='2026-12-19',
                )
            spy_replace.assert_called_once()
            self.assertEqual(1, summary['updated_evidence'])
            self.assertEqual(['sample_topic'], summary['refreshed_topics'])
            self.assertEqual('2026-12-19', summary['reviewed_at'])
            written = data_path.read_bytes()
            self.assertNotIn(b'\r\n', written)
            self.assertTrue(written.endswith(b'\n'))
            self.assertEqual([], product_help.check_stale_topics(data_path=data_path, root=root))

    def test_resolve_evidence_path_blocks_absolute_and_parent_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root.parent / 'outside_probe.py'
            for bad_rel in (
                '',
                '.',
                '../outside_probe.py',
                'sub/../../outside_probe.py',
                '/etc/passwd',
                '\\Windows\\win.ini',
                'C:\\Windows\\win.ini',
                'C:relative.py',
                str(outside),
            ):
                with self.assertRaises(ValueError, msg=f'Expected ValueError for {bad_rel!r}'):
                    product_help._resolve_evidence_path(root, bad_rel)

            payload = {'topics': [{
                'id': 'escape', 'title': '越界', 'status': 'implemented',
                'summary': 's', 'usage': 'u', 'details': 'd',
                'limits': 'l', 'verification': 'v', 'keywords': ['k'],
                'evidence': [{'path': '../outside_probe.py', 'sha256': '0' * 64}],
            }]}
            data_path = root / 'product_capabilities.json'
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with patch.object(product_help, 'ROOT', root), patch.object(product_help, 'DATA_PATH', data_path):
                with self.assertRaises(ValueError):
                    product_help.catalog()
                with self.assertRaises(ValueError):
                    product_help.check_stale_topics()
                with self.assertRaises(ValueError):
                    product_help.refresh_evidence_hashes(topics=['escape'], reviewed_at='2026-12-19')

    def test_cli_check_returns_nonzero_when_stale_topics_exist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / 'impl.py'
            evidence.write_bytes(b'v2\n')
            payload = {'topics': [{
                'id': 'stale_topic', 'title': '过期主题', 'status': 'implemented',
                'summary': 's', 'usage': 'u', 'details': 'd',
                'limits': 'l', 'verification': 'v', 'keywords': ['k'],
                'evidence': [{'path': 'impl.py', 'sha256': hashlib.sha256(b'v1\n').hexdigest()}],
            }]}
            data_path = root / 'product_capabilities.json'
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            stdout = io.StringIO()
            with patch.object(product_help, 'ROOT', root), patch.object(product_help, 'DATA_PATH', data_path), \
                 redirect_stdout(stdout):
                code = product_help.main(['--check'])
            self.assertNotEqual(0, code)
            self.assertEqual(1, code)
            report = json.loads(stdout.getvalue())
            self.assertEqual(1, report['stale_count'])
            self.assertEqual('stale_topic', report['stale_topics'][0]['id'])

    def test_public_source_and_core_tests_contain_zero_personal_privacy_terms(self):
        from memory_compiler import compiler

        root = Path(__file__).resolve().parents[1]

        # 1. Structured invariants: no personal curation maps or non-product aliases.
        self.assertEqual({}, compiler.CURATED_ASSOCIATIONS)

        compiler_tree = ast.parse((root / 'memory_compiler' / 'compiler.py').read_text(encoding='utf-8'))
        canonical_fn = None
        for node in ast.walk(compiler_tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'canonical':
                canonical_fn = node
                break
        self.assertIsNotNone(canonical_fn)
        canonical_strings = {
            n.value for n in ast.walk(canonical_fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        self.assertEqual({'Knowledge Bridge', '长期记忆系统'}, canonical_strings)

        archive_tree = ast.parse((root / 'knowledge_bridge' / 'session_archive.py').read_text(encoding='utf-8'))
        rebuild_fn = next(
            node for node in ast.walk(archive_tree)
            if isinstance(node, ast.FunctionDef) and node.name == 'rebuild_archive_display_cache'
        )
        common_value = None
        for node in ast.walk(rebuild_fn):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == 'common':
                        common_value = ast.literal_eval(node.value)
        self.assertEqual({'界渡': {'界渡', 'knowledge bridge', 'jiedu'}}, common_value)

        # 2. Verify salted digest scanner catches a synthetic canary before scanning the public tree.
        with tempfile.TemporaryDirectory() as tmp:
            canary_root = Path(tmp)
            (canary_root / 'docs').mkdir()
            (canary_root / 'docs' / 'sample.md').write_text('包含 示例哨兵 词条\n', encoding='utf-8')
            canary_digest = frozenset({
                hashlib.sha256(_PRIVATE_TERM_SALT + '示例哨兵'.encode('utf-8')).hexdigest()
            })
            canary_hits = _scan_salted_digests(canary_root, ('docs',), _PRIVATE_TERM_SALT, canary_digest, (4,))
            self.assertEqual(1, len(canary_hits))

        # 3. Anti-regression scan across public directories using irreversible salted digests only.
        scan_dirs = ('knowledge_bridge', 'memory_compiler', 'scripts', 'tests', 'static', 'docs')
        hits = _scan_salted_digests(root, scan_dirs, _PRIVATE_TERM_SALT, _PRIVATE_TERM_DIGESTS)
        self.assertEqual([], hits, f'Retired private identifier digest matched in public repo: {hits}')

    def test_writer_atomic_retries_permission_error_and_mcp_stdio_forwards_args(self):
        from knowledge_bridge import writer_core, durable_state
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'state.json'
            calls = {'n': 0}
            real_replace = durable_state.os.replace

            def flaky_replace(src, dst):
                calls['n'] += 1
                if calls['n'] == 1:
                    raise PermissionError('transient windows lock')
                return real_replace(src, dst)

            with patch.object(durable_state.os, 'replace', side_effect=flaky_replace), \
                 patch.object(durable_state.time, 'sleep'):
                writer_core.atomic(target, b'{"ok":true}')
            self.assertEqual(2, calls['n'])
            self.assertEqual(b'{"ok":true}', target.read_bytes())
            self.assertEqual([], list(Path(directory).glob('*.tmp')))

        script_path = Path(__file__).resolve().parents[1] / 'scripts' / 'mcp_stdio.py'
        script = script_path.read_text(encoding='utf-8')
        self.assertIn('*sys.argv[1:]', script)
        self.assertLess(script.index('*sys.argv[1:]'), script.index("'--transport', 'stdio'"))

        spec = importlib.util.spec_from_file_location('jiedu_test_mcp_stdio', script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._reject_non_stdio_transport(['--tool-profile', 'organizer'])
        mod._reject_non_stdio_transport(['--transport', 'stdio', '--tool-profile', 'core'])
        for bad_args in (
            ['--transport', 'localhost_http'],
            ['--transport=localhost_http'],
            ['--trans=localhost_http'],
            ['--transport'],
        ):
            with self.assertRaises(SystemExit, msg=f'Expected SystemExit for {bad_args}'):
                mod._reject_non_stdio_transport(bad_args)

    def test_new_navigation_obeys_registration_and_tool_switch(self):
        enabled = product_help.request_identity(
            tools_enabled=True,
            registered_operations=('product_status', 'source_archive_progress', 'source_archive_resume'),
        )
        self.assertIn('product_status、source_archive_progress、source_archive_resume', enabled)
        self.assertIn('仅在本轮实际注册且未被显式限制时调用', enabled)
        disabled = product_help.request_identity(
            tools_enabled=False,
            registered_operations=('product_status', 'source_archive_progress', 'source_archive_resume'),
        )
        self.assertIn('本轮工具关闭，不能调用诊断、恢复', disabled)
        self.assertNotIn('实际注册操作导航', disabled)
        for name in ('DSH', 'Claude'):
            selected, topics = product_help.select_topics('界渡 '+name+' 聊天归档')
            self.assertTrue(selected)
            self.assertIn('sources', topics)


if __name__ == '__main__':
    unittest.main()
