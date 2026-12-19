import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
import codebase_index as indexer


class CodebaseIndexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / 'project'
        self.root.mkdir()
        self.output = self.parent / 'index.json'

    def source(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, '-B', str(TOOLS / 'codebase_index.py'), *map(str, args)],
            capture_output=True, text=True, check=False,
        )

    def test_statements_and_import_spans(self):
        self.source('src/lib/core.py', 'class FileIndex:\n    async def search(self):\n        return []\n')
        self.source('src/lib/worker.py', 'from .core import (\n    FileIndex as Index,\n)\n')
        self.source('bin.py', 'import lib.core as core\n')
        index = indexer.build_index(self.root)
        cls, method = index['files']['src/lib/core.py']['symbols']
        self.assertEqual((cls['kind'], cls['line'], cls['end_line']), ('class', 1, 3))
        self.assertEqual((method['qualified_name'], method['kind']), ('FileIndex.search', 'method'))
        result = indexer.query_index(index, symbol='FileIndex')
        self.assertEqual(result['declarations'][0]['file'], 'src/lib/core.py')
        ref = result['references'][0]
        self.assertEqual((ref['file'], ref['line'], ref['module_candidate']),
                         ('src/lib/worker.py', 2, 'lib.core'))
        self.assertEqual(ref['targets'], [{'file': 'src/lib/core.py', 'symbol': 'FileIndex', 'line': 1}])
        sources = indexer.query_index(index, rdeps='src/lib/core.py')
        self.assertEqual([ref['file'] for ref in sources['references']], ['bin.py', 'src/lib/worker.py'])
        self.assertEqual(sources['evidence'], 'static_ast_only')

    def test_dynamic_ambiguous_and_unknown_are_explicit(self):
        self.source('pkg/mod.py', 'class A:\n    pass\n')
        self.source('src/pkg/mod.py', 'class A:\n    pass\n')
        self.source('main.py', 'import pkg.mod\nfrom missing import B\nimportlib.import_module(value)\n')
        index = indexer.build_index(self.root)
        result = indexer.query_index(index, deps='main.py')
        self.assertEqual([ref['resolution'] for ref in result['references']],
                         ['AMBIGUOUS_LOCAL', 'UNRESOLVED_MODULE', 'UNRESOLVED_DYNAMIC'])
        self.assertEqual(result['coverage']['unresolved'], 3)

    def test_deterministic_and_stale_after_edit_delete_or_create(self):
        self.source('main.py', 'class FileIndex: pass\n')
        self.source('helper.py', 'import main\n')
        first = indexer.build_index(self.root)
        self.assertEqual(first, indexer.build_index(self.root))
        indexer.write_index(first, self.output)
        self.assertEqual(first, indexer.load_current_index(self.output))
        self.source('main.py', 'class FileIndex: pass\n\n')
        with self.assertRaisesRegex(ValueError, 'STALE'):
            indexer.load_current_index(self.output)
        self.source('main.py', 'class FileIndex: pass\n')
        self.source('new.py', 'import main\n')
        with self.assertRaisesRegex(ValueError, 'STALE'):
            indexer.load_current_index(self.output)
        (self.root / 'new.py').unlink()
        (self.root / 'helper.py').unlink()
        with self.assertRaisesRegex(ValueError, 'STALE'):
            indexer.load_current_index(self.output)
        self.assertNotIn('helper.py', indexer.build_index(self.root)['files'])

    def test_scan_errors_and_unreadable_files(self):
        self.source('broken.py', 'def )\n')
        self.source('permissions.py', 'print(42)\n')
        self.source('frontend.ts', 'secret_literal\n')
        original = indexer.read_source

        def read(name, directory_fd):
            if name == 'permissions.py':
                raise PermissionError(errno.EACCES, 'simulated')
            return original(name, directory_fd)

        with patch.object(indexer, 'read_source', side_effect=read):
            index = indexer.build_index(self.root)
        files = index['files']
        self.assertEqual(files['permissions.py']['status'], 'READ_ERROR')
        self.assertEqual(files['broken.py']['line'], 1)
        self.assertEqual(files['broken.py']['status'], 'PARSE_ERROR')
        self.assertEqual(files['frontend.ts'], {'status': 'UNSUPPORTED', 'extension': '.ts'})
        self.assertNotIn('secret_literal', json.dumps(index))

    def test_private_generated_special_and_symlink_paths(self):
        outside = self.parent / 'outside'
        outside.mkdir()
        (outside / 'separate.py').write_text('class DoNotRead: pass\n')
        (self.root / 'escape').symlink_to(outside, target_is_directory=True)
        (self.root / 'linked.py').symlink_to(outside / 'separate.py')
        os.mkfifo(self.root / 'pipe.py')
        self.source('.ssh/script.py', 'class Excluded: pass\n')
        self.source('credentials.py', 'class Excluded: pass\n')
        self.source('dist/gen.py', 'class Excluded: pass\n')
        self.source('.opencode/plugin.py', 'class Included: pass\n')
        index = indexer.build_index(self.root)
        self.assertEqual(index['coverage']['exclusions']['filtered_name'], 3)
        self.assertEqual(index['files']['escape']['status'], 'SKIPPED_SYMLINK')
        self.assertEqual(index['files']['linked.py']['status'], 'SKIPPED_SYMLINK')
        self.assertEqual(index['files']['pipe.py']['status'], 'SKIPPED_SPECIAL')
        self.assertIn('.opencode/plugin.py', index['files'])
        self.assertNotIn('DoNotRead', json.dumps(index))
        with self.assertRaisesRegex(ValueError, 'symbolic link'):
            indexer.build_index(self.root / 'escape')

    def test_cli_scope_and_exit_codes(self):
        bad = self.cli('build', '--root', self.root, '--output', self.root / 'inside.json')
        self.assertEqual(bad.returncode, 2)
        self.assertFalse((self.root / 'inside.json').exists())
        built = self.cli('build', '--root', self.root, '--output', self.output)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertTrue(json.loads(built.stdout)['coverage']['empty'])
        self.assertEqual(self.output.stat().st_mode & 0o077, 0)
        self.assertEqual(self.cli('build', '--root', self.root, '--output', self.output).returncode, 2)
        self.assertEqual(self.cli('query', '--index', self.output, '--deps', '../secret.py').returncode, 2)
        self.source('main.py', 'class FileIndex: pass\n')
        stale = self.cli('query', '--index', self.output, '--symbol', 'FileIndex')
        self.assertEqual(stale.returncode, 2)
        self.assertIn('STALE', stale.stderr)

    def test_query_budget_is_bounded(self):
        self.source('main.py', 'class FileIndex: pass\n')
        for i in range(50):
            self.source(f'uses_{i:02}.py', 'from main import FileIndex\n')
        indexer.write_index(indexer.build_index(self.root), self.output)
        process = self.cli('query', '--index', self.output, '--symbol', 'FileIndex', '--limit', 200)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertLessEqual(len(process.stdout.encode()), indexer.MAX_QUERY_BYTES)
        result = json.loads(process.stdout)
        self.assertEqual(result['total_references'], 50)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['declarations'][0]['file'], 'main.py')



if __name__ == '__main__':
    unittest.main()
