"""Actual Verus checks of the output-byte model and ghost return interface."""
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.verifier import RustVerifier, discover_verus
from Carina_B.carina_b.output_support import OUTPUT_MODULE_DECLARATION


SUPPORT = Path(__file__).resolve().parents[1] / 'carina_b/output_trace_support.rs'


@unittest.skipUnless(discover_verus(), 'Verus is not installed')
class OutputTraceSupportTests(unittest.TestCase):
    def verify(self, body, expected='proved'):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'trace.rs'
            source.write_text(OUTPUT_MODULE_DECLARATION + 'use vstd::prelude::*;\nverus! {\n' +
                              body + '\n}\n',
                              encoding='utf-8')
            result = RustVerifier(crate_type='lib').verify(source, root / 'proof')
            self.assertEqual(result['status'], expected, Path(result['log']).read_text())
            return result

    def test_decimal_model_handles_zero_sign_and_integer_boundaries(self):
        values = (0, 1, -1, 9, 10, -10, 123, -123,
                  -(2 ** 63), 2 ** 63 - 1, 2 ** 64 - 1,
                  -(2 ** 127), 2 ** 127 - 1, 2 ** 128 - 1)
        proofs = []
        for index, value in enumerate(values):
            byte_sequence = 'seq![' + ', '.join(str(byte) + 'u8' for byte in
                                              str(value).encode('utf-8')) + ']'
            proofs.append('proof fn decimal_case_' + str(index) + '() {\n' +
                          '    reveal_with_fuel(_carina_output::unsigned_decimal, 40);\n' +
                          '    assert(_carina_output::decimal(' + str(value) + ') == ' +
                          byte_sequence + ');\n}')
        self.verify('\n'.join(proofs))

    def test_ghost_output_sequences_literal_integer_and_newline_bytes(self):
        self.verify('''
fn output(number: i64) -> (result: Ghost<Seq<u8>>)
    requires 0 <= number < 10,
    ensures result@ == seq![120u8, (48 + number) as u8, 10u8],
{
    let ghost mut output_trace: Seq<u8> = Seq::empty();
    proof { output_trace = output_trace + seq![120u8]; }
    proof { output_trace = output_trace + _carina_output::render(number); }
    proof { output_trace = output_trace + seq![10u8]; }
    proof { assert(output_trace =~= seq![120u8, (48 + number) as u8, 10u8]); }
    Ghost(output_trace)
}
''')

    def test_original_return_and_ghost_trace_can_be_returned_together(self):
        self.verify('''
fn output(number: u64) -> (result: (u64, Ghost<Seq<u8>>))
    ensures result.0 == number,
            result.1@ == _carina_output::decimal(number as int) + seq![10u8],
{
    let ghost mut output_trace: Seq<u8> = Seq::empty();
    proof {
        output_trace = output_trace + _carina_output::decimal(number as int) + seq![10u8];
    }
    (number, Ghost(output_trace))
}
''')

    def test_generic_integer_render_preserves_mathematical_value(self):
        proofs = []
        for kind in ('i8', 'i16', 'i32', 'i64', 'i128', 'isize',
                     'u8', 'u16', 'u32', 'u64', 'u128', 'usize'):
            proofs.append('proof fn render_' + kind + '(value: ' + kind + ') {\n' +
                          '    assert(_carina_output::render(value) == ' +
                          '_carina_output::decimal(value as int));\n}')
        self.verify('\n'.join(proofs))

    def test_generic_integer_render_rejects_noninteger_values(self):
        self.verify('''
fn output(value: bool) -> (result: Ghost<Seq<u8>>)
{
    let ghost output_trace = _carina_output::render(value);
    Ghost(output_trace)
}
''', expected='spec_error')

    def test_missing_output_bytes_fail_the_output_contract(self):
        self.verify('''
fn output() -> (result: Ghost<Seq<u8>>)
    ensures result@ == seq![49u8, 120u8, 49u8, 61u8, 49u8, 10u8],
{
    let ghost output_trace = seq![49u8, 120u8, 49u8, 10u8];
    Ghost(output_trace)
}
''', expected='unproved')


if __name__ == '__main__':
    unittest.main()
