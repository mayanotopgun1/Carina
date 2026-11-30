"""External output models retain complete checking and portable run artifacts."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.output_support import (OUTPUT_MODULE_DECLARATION,
    OutputSupportError, SUPPORT, materialize_output_support)
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


class OutputSupportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_composition_uses_a_root_reference_instead_of_inline_fixed_definitions(self):
        original = 'fn emit(number: i64) { println!("{}", number); }'
        source = compose_verus(original, {'functions': [{
            'name': 'emit', 'spec': '', 'contract': 'ensures true,', 'attributes': []}]})
        self.assertTrue(source.startswith(OUTPUT_MODULE_DECLARATION))
        self.assertLess(source.index('mod _carina_output;'), source.index('verus!'))
        self.assertNotIn('pub trait Integer', source)
        self.assertNotIn('spec fn unsigned_decimal', source)
        self.assertIn('_carina_output::render', source)
        path = self.root / 'verification.rs'
        path.write_text(source)
        audit = materialize_output_support(path)
        self.assertEqual(Path(audit['path']).read_bytes(), SUPPORT.read_bytes())
        self.assertEqual(materialize_output_support(path), audit)

    def test_non_output_and_historical_inline_units_need_no_external_file(self):
        for index, source in enumerate((
            'fn main() {}',
            'use vstd::prelude::*; verus! { mod _carina_output { } fn main() {} }',
            '// ' + OUTPUT_MODULE_DECLARATION.replace('\n', '\n// '),
            'const TEXT: &str = r###"' + OUTPUT_MODULE_DECLARATION + '"###;',
            'mod _carina_output;',
        )):
            with self.subTest(source=source):
                path = self.root / ('unit' + str(index) + '.rs')
                path.write_text(source)
                self.assertIsNone(materialize_output_support(path))
                self.assertFalse((path.parent / '_carina_output.rs').exists())

    def test_modified_library_is_preserved_and_blocks_verus_as_a_tool_error(self):
        source = OUTPUT_MODULE_DECLARATION + 'use vstd::prelude::*; verus! { fn f() {} }'
        path = self.root / 'verification.rs'
        path.write_text(source)
        companion = self.root / '_carina_output.rs'
        companion.write_text('// local variation\n')
        with self.assertRaises(OutputSupportError):
            materialize_output_support(path)
        with patch('Carina_B.carina_b.verifier.run_process') as process:
            result = RustVerifier([sys.executable], crate_type='lib').verify(path, self.root / 'proof')
        process.assert_not_called()
        self.assertEqual(result['status'], 'tool_error')
        self.assertEqual(result['execution_status'], 'error')
        self.assertEqual(companion.read_text(), '// local variation\n')
        self.assertEqual(path.read_text(), source)
        self.assertIn('existing file preserved', Path(result['log']).read_text())

    def test_fixed_library_primary_errors_are_distinct_from_user_errors_with_library_notes(self):
        path = self.root / 'verification.rs'
        path.write_text(OUTPUT_MODULE_DECLARATION + 'use vstd::prelude::*; verus! { fn f() {} }')
        library = self.root / '_carina_output.rs'
        for label, diagnostic, expected in (
            ('library', 'error[E0308]: mismatched types\n --> ' + str(library) + ':10:1\n',
             'tool_error'),
            ('user', 'error[E0277]: the trait bound is not satisfied\n --> ' + str(path) +
             ':5:1\nnote: required by a bound in render\n --> ' + str(library) + ':65:1\n',
             'spec_error'),
        ):
            with self.subTest(label=label), patch('Carina_B.carina_b.verifier.run_process', return_value={
                    'status': 'ok', 'stdout': '', 'stderr': diagnostic, 'returncode': 1}):
                result = RustVerifier([sys.executable], crate_type='lib').verify(path, self.root / label)
            self.assertEqual(result['status'], expected)
            self.assertEqual(Path(result['log']).read_text(), diagnostic)

    def test_external_definitions_cannot_introduce_unchecked_trust(self):
        path = self.root / 'verification.rs'
        path.write_text(OUTPUT_MODULE_DECLARATION + 'use vstd::prelude::*; verus! { fn f() {} }')
        invalid = self.root / 'invalid_support.rs'
        invalid.write_text('use vstd::prelude::*; verus! { #[verifier::external_body] fn hidden() {} }')
        with patch('Carina_B.carina_b.output_support.SUPPORT', invalid), \
                patch('Carina_B.carina_b.verifier.run_process') as process:
            result = RustVerifier([sys.executable], crate_type='lib').verify(path, self.root / 'proof')
        process.assert_not_called()
        self.assertEqual(result['status'], 'tool_error')
        self.assertIn('fixed stdout support is invalid', result['reason'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_archived_companions_still_prove_correct_bytes_and_reject_missing_bytes(self):
        expected = 'ensures result@ =~= seq![49u8, 120u8, 49u8, 61u8, 49u8, 10u8],'
        for label, implementation, verdict in (
                ('correct', 'println!("{}x{}={}", 1i64, 1i64, 1i64);', 'proved'),
                ('incorrect', 'println!("{}x{}", 1i64, 1i64);', 'unproved')):
            with self.subTest(label=label):
                directory = self.root / label
                directory.mkdir()
                path = directory / 'verification.rs'
                source = compose_verus('fn emit() {' + implementation + '}', {'functions': [{
                    'name': 'emit', 'spec': '', 'contract': expected, 'attributes': []}]})
                path.write_text(source)
                materialize_output_support(path)
                archive = self.root / ('archived_' + label)
                shutil.copytree(directory, archive)
                shutil.rmtree(directory)
                result = RustVerifier(crate_type='lib').verify(archive / path.name, archive / 'proof')
                self.assertEqual(result['status'], verdict, Path(result['log']).read_text())
                self.assertEqual(result['output_support']['sha256'],
                                 materialize_output_support(archive / path.name)['sha256'])
                self.assertNotIn('--verify-only', ' '.join(result['command']))
                recorded = json.loads((archive / 'proof/verification.json').read_text())
                self.assertEqual(recorded['output_support'], result['output_support'])


if __name__ == '__main__':
    unittest.main()
