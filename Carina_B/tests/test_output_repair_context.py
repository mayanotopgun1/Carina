"""Captured repair requests retain output semantics without repeated impls."""
import copy
import unittest

from Carina_B.arifact.agent.Agent3_ProofRepair.agent import ProofRepairAgent
from Carina_B.carina_b.repair_context import (CONTEXT_RESOURCES, SUPPORT,
                                            output_repair_context)


class CapturingClient:
    def __init__(self):
        self.calls = []

    def complete_json(self, stage, local_id, prompt, payload, validator, schema):
        self.calls.append(copy.deepcopy(payload))
        answer = ({'kind': 'proof_completion'} if stage == 'agent3-diagnose' else
                  {'reason': 'Captured local fixture.', 'annotations': []}
                  if stage == 'agent3-repair-PS3' else
                  {'functions': [], 'annotations': []} if stage == 'agent3-repair-EX1' else
                  {'reason': 'Captured local fixture.', 'functions': []})
        validator(answer)
        return answer


class OutputRepairContextTests(unittest.TestCase):
    source = ('#[path = "_carina_output.rs"]\nmod _carina_output;\n'
              'use vstd::prelude::*;\nverus! {\n'
              'fn solve(x: i64) -> Ghost<Seq<u8>> {\n'
              '    let ghost bytes = _carina_output::render(x);\n'
              '    Ghost(bytes)\n}\n}\n')
    log = 'error: postcondition not satisfied\n  --> verification.rs:7:5\n'

    @staticmethod
    def legacy_support():
        canonical = SUPPORT.read_text(encoding='utf-8')
        if 'mod _carina_output {' in canonical:
            return canonical
        return canonical.replace('use vstd::prelude::*;\n\nverus! {\n',
                                 'mod _carina_output {\nuse vstd::prelude::*;\n\n', 1)

    def assert_math_available(self, model):
        canonical = SUPPORT.read_text(encoding='utf-8')
        math_start = canonical.index('pub open spec fn unsigned_decimal')
        self.assertIn(canonical[math_start:canonical.rfind('\n}')], model)
        self.assertIn('pub trait Integer', model)
        self.assertIn('i8, i16, i32, i64, i128, isize, u8, u16, u32, u64, u128, usize', model)
        self.assertIn('to_int(self) equals self as int', model)
        self.assertNotIn('impl Integer for', model)

    def test_every_repair_request_keeps_exact_source_and_compact_real_output_math(self):
        client = CapturingClient()
        agent = ProofRepairAgent(client)
        specification = {'functions': [{'name': 'solve', 'spec': '', 'contract': '',
                                       'attributes': []}]}
        sites = [{'id': 'solve.entry', 'function': 'solve', 'kind': 'proof',
                  'line': 6, 'context': 'let ghost bytes = _carina_output::render(x);'}]
        agent.diagnose(self.source, self.log, ['solve'], 'fixture')
        agent.situation1(self.source, self.log, ['solve'], 'fixture')
        agent.situation2(self.source, self.log, ['solve'], 'fixture', specification)
        agent.proof_completion(self.source, self.log, ['solve'], 'fixture', sites, [])
        agent.situation3(self.source, self.log, ['solve'], 'fixture', specification,
                         'fn solve(x: i64) { println!("{}", x); }')
        self.assertEqual(len(client.calls), 5)
        for payload in client.calls:
            self.assertEqual(payload['source'], self.source)
            self.assertEqual(payload['verification_log'], self.log)
            self.assert_math_available(payload['output_model'])
        self.assertEqual(client.calls[3]['sites'], sites)

    def test_legacy_projection_preserves_target_lines_and_does_not_mutate_input(self):
        library = self.legacy_support()
        source = ('use vstd::prelude::*;\nverus! {\nfn before() {}\n' + library +
                  '\nfn solve(x: i64) { let ghost bytes = _carina_output::render(x); }\n}\n')
        original = str(source)
        line = source[:source.index('fn solve')].count('\n') + 1
        log = 'error: assertion failed\n  --> verification.rs:' + str(line) + ':1\n'
        client = CapturingClient()
        ProofRepairAgent(client).diagnose(source, log, ['solve'], 'fixture')
        payload = client.calls[0]
        projected = payload['source']
        self.assertEqual(source, original)
        self.assertEqual(projected.count('\n'), source.count('\n'))
        self.assertEqual(projected.splitlines()[line - 1], source.splitlines()[line - 1])
        self.assertNotIn('impl Integer for', projected)
        self.assertNotIn('pub open spec fn unsigned_decimal', projected)
        self.assertIn('fn before() {}', projected)
        self.assert_math_available(payload['output_model'])
        self.assertLess(len(projected) + len(payload['output_model']), len(source))

    def test_modified_or_unrelated_modules_remain_complete(self):
        modified = self.legacy_support().replace('self as int', '(self as int) + 1', 1)
        for source in (modified + '\nfn solve() {}',
                       'mod _carina_output { pub fn render() {} }\nfn solve() {}',
                       'mod _carina_output;\nfn solve() {}',
                       '#[path = "custom.rs"] mod _carina_output;\nfn solve() {}'):
            with self.subTest(source=source[:80]):
                self.assertEqual(output_repair_context(source, self.log), {'source': source})

    def test_library_diagnostics_show_the_complete_relevant_implementation(self):
        log = 'error: assertion failed\n  --> /case/_carina_output.rs:20:5\n'
        payload = output_repair_context(self.source, log)
        self.assertEqual(payload['source'], self.source)
        self.assertIn(SUPPORT.read_text(encoding='utf-8'), payload['output_model'])
        inline = self.legacy_support() + '\nfn solve() {}\n'
        line = inline[:inline.index('unsigned_decimal')].count('\n') + 1
        inline_log = 'error: assertion failed\n  --> verification.rs:' + str(line) + ':1\n'
        self.assertEqual(output_repair_context(inline, inline_log), {'source': inline})

    def test_comments_strings_and_invalid_source_do_not_hide_text(self):
        for source in (
            '/*\n' + self.legacy_support() + '\n*/\nfn solve() {}',
            'const TEXT: &str = r####"' + self.legacy_support() + '"####;\nfn solve() {}',
            '/* #[path = "_carina_output.rs"] mod _carina_output; */\nfn solve() {}',
            'mod _carina_output; fn solve() { let s = "unterminated; }',
        ):
            with self.subTest(source=source[:80]):
                self.assertEqual(output_repair_context(source, self.log), {'source': source})

    def test_projection_dependencies_are_available_to_checkpoint_identity(self):
        self.assertIn(SUPPORT, CONTEXT_RESOURCES)
        self.assertIn('repair_context.py', {path.name for path in CONTEXT_RESOURCES})
        self.assertTrue(all(path.is_file() for path in CONTEXT_RESOURCES))

    def test_repair_agent_strips_user_comments_from_source_and_implementation(self):
        source = (
            'verus! {\n'
            '// misleading comment\n'
            'fn solve(x: i64) -> i64 {\n'
            '    /* carina-ps3-begin:solve.entry:proof */\n'
            '    assert(x >= 0);\n'
            '    /* carina-ps3-end */\n'
            '    /* block hint */ x\n'
            '}\n'
            '}\n'
        )
        implementation = 'fn solve(x: i64) -> i64 {\n    // WA bug here\n    x\n}\n'
        client = CapturingClient()
        agent = ProofRepairAgent(client)
        spec = {'functions': [{'name': 'solve', 'spec': '', 'contract': '', 'attributes': []}]}
        agent.situation3(source, self.log, ['solve'], 'fixture', spec, implementation)
        payload = client.calls[0]
        self.assertNotIn('misleading comment', payload['source'])
        self.assertNotIn('block hint', payload['source'])
        self.assertIn('/* carina-ps3-begin:solve.entry:proof */', payload['source'])
        self.assertEqual(payload['source'].count('\n'), source.count('\n'))
        self.assertNotIn('WA bug here', payload['implementation'])
        self.assertEqual(payload['implementation'].count('\n'), implementation.count('\n'))


if __name__ == '__main__':
    unittest.main()
