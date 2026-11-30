import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import digest, load_sample
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.inventory import mask_source
from Carina_B.carina_b.pipeline import run_pipeline, run_stage
from Carina_B.carina_b.storage import checkpoint, read_json, validate_checkpoint, write_json
from Carina_B.carina_b.verifier import discover_verus


def recorded_concept_mapping(spec):
    """Name the mathematical inputs/results in these recorded test fixtures."""
    mapping = []
    for function in re.finditer(r'\bspec\s+fn\s+(\w+)\s*\(([^)]*)\)', spec):
        name, parameters = function.groups()
        for parameter in re.findall(r'\b(\w+)\s*:', parameters):
            mapping.append({'concept': '输入 ' + parameter,
                            'spec_symbols': [name + '.' + parameter]})
        mapping.append({'concept': name + ' 的计算结果',
                        'spec_symbols': [name + '.result']})
    return mapping


def recorded_abstract_spec(spec, contract, attributes=None):
    """Prepare a fixed requirement-round answer before any source binding.

    Existing orchestration fixtures describe one target relation. Convert its
    free program identifiers to explicit symbols; keep mathematical operators,
    constants and predicates in the first-round response, rather than allowing
    the second fixture response to choose a different contract.
    """
    contract = re.sub(r'\b_carina_spec_\w+\b', '{{spec}}', contract)
    clean = mask_source(contract)
    reserved = set(('requires ensures recommends decreases forall exists choose '
                    'as int nat bool true false if else match old let mut '
                    'i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize '
                    'Self Seq Set Map Multiset Ghost Tracked spec').split())
    quantified = set()
    for quantifier in re.finditer(r'\b(?:forall|exists|choose)\s*\|([^|]*)\|', clean):
        quantified.update(re.findall(r'\b([A-Za-z_]\w*)\s*:', quantifier.group(1)))
    symbols = []
    edits = []
    tagged = [(match.start(), match.end()) for match in re.finditer(r'\{\{[^{}]+\}\}', contract)]
    for match in re.finditer(r'\b[A-Za-z_]\w*\b', clean):
        name = match.group()
        if (name in reserved or name in quantified
                or any(start <= match.start() < end for start, end in tagged)
                or re.search(r'(?:::|\.)\s*$', clean[:match.start()])
                or re.match(r'\s*\(', clean[match.end():])):
            continue
        if name not in symbols:
            symbols.append(name)
        edits.append((match.start(), match.end(), '{{' + name + '}}'))
    for start, end, replacement in reversed(edits):
        contract = contract[:start] + replacement + contract[end:]
    symbols = list(dict.fromkeys(symbols + [name for name in re.findall(
        r'\{\{([A-Za-z_]\w*)\}\}', contract) if name != 'spec']))
    mapping = recorded_concept_mapping(spec)
    mapping.extend({'concept': '固定测试需求的符号 ' + symbol, 'spec_symbols': [symbol]}
                   for symbol in symbols)
    return {'spec': spec, 'contract': contract, 'concept_mapping': mapping,
            'attributes': list(attributes or [])}


def recorded_source_bindings(payload):
    """Only bind free symbols to the selected function's actual interface."""
    from Carina_B.carina_b.spec_bindings import required_symbols
    from Carina_B.carina_b.inventory import inspect_source
    source = '\n'.join(re.sub(r'^\d+ \| ?', '', line)
                       for line in payload['source'].splitlines())
    function = next(item for item in inspect_source(source)['functions']
                    if item['name'] == payload['target']['name'])
    parameters = re.findall(r'\b([A-Za-z_]\w*)\s*:', function['signature'].split('->', 1)[0])
    abstract = {key: payload[key] for key in ('spec', 'contract', 'concept_mapping', 'annotations', 'attributes')
                if key in payload}
    symbols = sorted(required_symbols(abstract))
    input_symbols = [symbol for symbol in symbols if symbol != 'result']
    bindings = []
    for symbol in symbols:
        if symbol == 'result':
            expression = 'result' if function['return_type'] else None
        elif symbol in parameters:
            expression = symbol
        elif len(input_symbols) == len(parameters) == 1:
            expression = parameters[0]
        else:
            expression = None
        bindings.append({'symbol': symbol, 'expression': expression})
    return {'bindings': bindings, 'locations': [
        {'annotation': number, 'site': None}
        for number, _ in enumerate(payload.get('annotations', []))]}


class RecordedClient:
    def __init__(self):
        self.model = 'unit-test-client'
        self.calls = []
        self.diagnosis_calls = []
        self.diagnosis = 'proof_completion'
        self.diagnoses = None
        self.fail_round2 = False
        self.fail_spec = False
        self.fail_spec_round2 = False
        self.fail_function = None
        self.functions = None
        self.specs = {}
        self.repair = {'reason': 'No additional proof annotation selected.', 'functions': []}
        self.syntax_repair = {'reason': 'No syntax correction selected.', 'functions': []}
        self.proof_completion = {'reason': 'No local proof addition selected.', 'annotations': []}
        self.fail_repair = False
        self.requirement = 'For any integer below 10, return its successor.'

    def complete_json(self, stage, sample_id, system, payload, validator, schema):
        if stage == 'agent3-diagnose':
            self.diagnosis_calls.append(payload)
            value = {'kind': next(self.diagnoses) if self.diagnoses is not None else self.diagnosis}
            validator(value)
            return value
        self.calls.append((stage, payload))
        if stage == 'agent1-req-round1':
            value = {'requirement': self.requirement}
        elif stage == 'agent1-req-round2':
            if self.fail_round2:
                raise LLMError('unit-test temporary failure')
            value = {'functions': self.functions if self.functions is not None else [
                {'name': 'solve', 'signature': 'fn solve(x: i32) -> i32',
                 'description': 'Compute the requested result for x.',
                 'variable_mapping': [{'concept': 'input', 'binding': 'parameter x in solve'}]},
                {'name': 'main', 'signature': 'fn main()',
                 'description': 'Program entry, with unit return type.', 'variable_mapping': []},
            ]}
        elif stage == 'agent2-spec-round1':
            if self.fail_spec:
                raise LLMError('unit-test temporary spec failure')
            definitions = list(dict.fromkeys(item['spec'] for item in self.specs.values()
                                            if item.get('spec', '').strip()))
            spec = ('\n\n'.join(definitions) if definitions else
                    'pub open spec fn successor(x: int) -> int { x + 1 }')
            first = next(iter(self.specs.values()), {})
            contract = first.get('contract', 'requires 0 <= x < 10, ensures result == x + 1,')
            value = recorded_abstract_spec(spec, contract, first.get('attributes', []))
        elif stage == 'agent2-spec-round2':
            name = payload['target']['name']
            if self.fail_spec_round2 or name == self.fail_function:
                raise LLMError('unit-test temporary spec binding failure')
            value = recorded_source_bindings(payload)
        elif stage == 'agent3-repair-PS1':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.repair
        elif stage == 'agent3-repair-PS2':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.syntax_repair
        elif stage == 'agent3-repair-PS3':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.proof_completion
        elif stage == 'agent4-req-trans':
            value = {'requirement': '1. Return the successor of an integer below 10.'}
        elif stage == 'agent5-drift-check':
            value = {'verdict': 'consistent', 'summary': '无实质语义偏移。', 'differences': []}
        elif stage == 'agent6-test-gen':
            value = {
                'mode': payload['mode'],
                'cases': [{
                    'id': 'T1', 'diff_id': 'general', 'purpose': '基本检查',
                    'stdin': '', 'oracle': {'kind': 'tokens', 'expected': ''},
                }],
            }
        else:
            raise AssertionError(stage)
        validator(value)
        return value


def recorded_verifier(response):
    """Persist the mock diagnostic so feedback processing reads actual files."""
    def verify(source, directory):
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / 'verification.log'
        log.write_text(response.get('reason', 'Recorded ' + response['status']) + '\n', encoding='utf-8')
        return {**response, 'unit': str(source), 'log': str(log)}
    return verify


class PipelineTests(unittest.TestCase):
    def setUp(self):
        from Carina_B.carina_b.config import RunConfig, config_scope
        configuration = config_scope(RunConfig(req_round2_enabled=True))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def fixture(self, root):
        path = root / 'sample.json'
        path.write_text(json.dumps({'description': 'For 0<=x<10, return x+1.',
                                    'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
                                    'correctness': False}))
        return load_sample(path), root / 'run1'

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_full_pipeline_ends_at_verus(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            result = run_pipeline(sample, run, client)
            self.assertEqual(result['run_status'], 'complete')
            self.assertEqual(result['verification']['status'], 'proved')
            self.assertEqual(result['verification']['execution_status'], 'complete')
            self.assertEqual(result['verification']['verification_outcome'], 'proved')
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2', 'agent2-spec-round1',
                              'agent2-spec-round2', 'agent2-spec-round2',
                              'agent4-req-trans', 'agent5-drift-check'])
            self.assertEqual(set(read_json(run / '.debug/stages.json')),
                             {'agent1', 'agent2', 'verify', 'agent4', 'agent5', 'agent6'})
            self.assertEqual(set(path.name for path in run.iterdir()),
                             {'.debug', 'agent1', 'agent2', 'agent4', 'agent5', 'agent6', 'result.json'})

    def test_full_pipeline_separates_verification_outcome_from_execution_failure(self):
        # These are recorded verifier responses for orchestration regression,
        # rather than claims about any dataset submission.
        cases = (
            ('unproved', 'complete', 'unproved', False),
            ('unsupported', 'complete', 'inconclusive', None),
            ('spec_error', 'complete', 'inconclusive', None),
            ('no_goals', 'complete', 'inconclusive', None),
            ('tool_error', 'error', 'inconclusive', None),
        )
        for detail, execution, outcome, proven in cases:
            with self.subTest(detail=detail), tempfile.TemporaryDirectory() as tmp:
                sample, run = self.fixture(Path(tmp))
                response = {'status': detail, 'proven': proven, 'reason': 'Recorded ' + detail}
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=recorded_verifier(response)) as verify:
                    result = run_pipeline(sample, run, RecordedClient())
                verify.assert_called_once()
                expected_run = 'complete' if execution == 'complete' else 'failed'
                self.assertEqual(result['run_status'], expected_run)
                verification = result['verification']
                self.assertEqual(verification['status'], detail)
                self.assertEqual(verification['execution_status'], execution)
                self.assertEqual(verification['verification_outcome'], outcome)
                self.assertIs(verification['proven'], proven)
                self.assertIn('Recorded ' + detail, verification['reason'])
                self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], expected_run)
                self.assertEqual(read_json(run / 'result.json')['run_status'], expected_run)

    def test_verify_stage_summary_reports_completion_without_claiming_a_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            calls = list(client.calls)
            for detail, expected_run, execution, outcome in (
                ('unproved', 'complete', 'complete', 'unproved'),
                ('spec_error', 'complete', 'complete', 'inconclusive'),
                ('unsupported', 'complete', 'complete', 'inconclusive'),
                ('tool_error', 'failed', 'error', 'inconclusive'),
            ):
                with self.subTest(detail=detail), patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                                                       side_effect=recorded_verifier({'status': detail})):
                    client.diagnosis = 'syntax' if detail == 'spec_error' else 'proof_completion'
                    result = run_stage('verify', sample, run, client)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], outcome)
                summary = read_json(run / 'result.json')
                self.assertEqual(summary['run_status'], expected_run)
                self.assertEqual(summary['last_stage'], 'verify')
                self.assertEqual(summary['verification']['status'], detail)
                self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], expected_run)
            self.assertEqual(client.calls[:-6], calls)
            self.assertEqual([stage for stage, _ in client.calls[-6:]],
                             ['agent3-repair-PS3'] * 3 + ['agent3-repair-PS2'] * 3)

    def test_ps4_ends_pipeline_without_repairs_or_cheating_and_preserves_initial_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.diagnosis = 'other'
            response = {'status': 'unproved', 'reason': 'Synthetic original proof failure',
                        'counts': {'verified': 0, 'errors': 1}}
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=recorded_verifier(response)) as verify, \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                result = run_pipeline(sample, run, client, repair_iterations=3,
                                      cheat=True, cheat_iterations=2)
            verify.assert_called_once()
            cheat.assert_not_called()
            self.assertEqual(result['run_status'], 'complete')
            verification = result['verification']
            self.assertEqual(verification['status'], 'unproved')
            self.assertEqual(verification['verification_outcome'], 'unproved')
            self.assertEqual(verification['unit'], str(run / 'agent2/verification.rs'))
            self.assertFalse(verification['input_modified'])
            self.assertEqual(verification['repair']['situation'], 'PS4')
            self.assertEqual(verification['repair']['label'], '其他')
            self.assertEqual(verification['repair']['stop_reason'], 'other')
            self.assertFalse(verification['repair']['applied'])
            self.assertTrue(verification['cheat']['enabled'])
            self.assertFalse(verification['cheat']['entered'])
            self.assertEqual(verification['cheat']['iterations'], 0)
            self.assertEqual(verification['cheat']['stop_reason'], 'other')
            self.assertEqual(len(client.diagnosis_calls), 1)
            self.assertFalse(any(stage.startswith('agent3-repair') for stage, _ in client.calls))
            self.assertEqual(read_json(run / 'agent3/round1/diagnosis.json'), {'kind': 'other'})
            self.assertEqual(read_json(run / 'agent2/verification.json'), verification)
            self.assertEqual(read_json(run / 'result.json'), result)
            self.assertEqual(result['artifacts']['repair_diagnosis'], 'agent3/round1/diagnosis.json')
            self.assertFalse((run / 'agent3/verification.rs').exists())
            self.assertFalse((run / 'agent3/verification.log').exists())
            self.assertFalse((run / 'agent3/verification.json').exists())
            self.assertFalse((run / 'agent3/round2').exists())
            self.assertFalse((run / 'agent3/EX1').exists())
            self.assertNotIn('cheat_verification', result)

    def test_actual_round_boundary_survives_failed_second_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.fail_round2 = True
            with self.assertRaises(LLMError):
                run_stage('agent1', sample, run, client)
            self.assertTrue((run / 'agent1/req_round1.json').is_file())
            self.assertFalse((run / 'agent1/req.json').exists())
            self.assertEqual(read_json(run / 'result.json')['run_status'], 'failed')
            client.fail_round2 = False
            run_stage('agent1', sample, run, client)
            self.assertEqual(sum(s == 'agent1-req-round1' for s, p in client.calls), 1)
            self.assertNotIn('correctness', json.dumps(client.calls))

    def test_repeating_a_completed_agent1_regenerates_both_rounds_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent1', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2'] * 2)
            self.assertNotIn('stage_generation', json.dumps(client.calls))

    def test_completed_agent1_round_aliases_regenerate_the_explicitly_selected_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.calls.clear()
            run_stage('agent1_round1', sample, run, client)
            run_stage('agent1_round2', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2'])

    def test_repeating_completed_agent2_regenerates_only_specification_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            requirement = (run / 'agent1/req.json').read_bytes()
            client.calls.clear()
            run_stage('agent2', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent2-spec-round1', 'agent2-spec-round2', 'agent2-spec-round2'])
            self.assertEqual((run / 'agent1/req.json').read_bytes(), requirement)

    def test_failed_fresh_execution_resumes_its_own_rounds_instead_of_an_older_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            client.calls.clear()
            client.fail_function = 'main'
            with self.assertRaises(LLMError):
                run_stage('agent2', sample, run, client)
            generation = read_json(run / '.debug/stages.json')['agent2']['generation']
            client.fail_function = None
            run_stage('agent2', sample, run, client)
            self.assertEqual(read_json(run / '.debug/stages.json')['agent2']['generation'], generation)
            self.assertEqual([stage for stage, _ in client.calls].count('agent2-spec-round1'), 1)
            self.assertEqual([payload['target']['name'] for stage, payload in client.calls
                              if stage == 'agent2-spec-round2'], ['solve', 'main', 'main'])

    def test_incomplete_pipeline_reuses_completed_upstream_but_completed_pipeline_reruns_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.fail_spec = True
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=recorded_verifier({'status': 'proved'})):
                with self.assertRaises(LLMError):
                    run_pipeline(sample, run, client, repair_iterations=0, cheat=False)
                client.fail_spec = False
                run_pipeline(sample, run, client, repair_iterations=0, cheat=False)
                self.assertEqual([stage for stage, _ in client.calls].count('agent1-req-round1'), 1)
                self.assertEqual([stage for stage, _ in client.calls].count('agent1-req-round2'), 1)
                run_pipeline(sample, run, client, repair_iterations=0, cheat=False)
            self.assertEqual([stage for stage, _ in client.calls].count('agent1-req-round1'), 2)
            self.assertEqual([stage for stage, _ in client.calls].count('agent1-req-round2'), 2)
            self.assertEqual([stage for stage, _ in client.calls].count('agent2-spec-round1'), 3)

    def test_pipeline_resumes_between_stages_without_regenerating_saved_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.calls.clear()
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=recorded_verifier({'status': 'proved'})):
                run_pipeline(sample, run, client, repair_iterations=0, cheat=False)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent2-spec-round1', 'agent2-spec-round2', 'agent2-spec-round2',
                              'agent4-req-trans', 'agent5-drift-check'])

    def test_cached_requirements_gain_display_metadata_without_regeneration(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            spec = (run / 'agent2/spec_round2.json').read_bytes()
            calls = list(client.calls)
            paths = [run / 'agent1' / name for name in ('req_round1.json', 'req.json')]
            # Reproduce checkpoints written before the local display field existed.
            for path in paths:
                value = read_json(path)
                del value['original_requirement']
                del value['correctness']
                write_json(path, value)
                state_path = run / '.debug/checkpoints' / ('agent1__' + path.name + '.json')
                state = read_json(state_path)
                state['artifact_digest'] = digest(value)
                write_json(state_path, state)
            with config_scope(RunConfig(req_round2_enabled=True, reuse_cache=True)):
                run_stage('agent1', sample, run, client)
            self.assertEqual(client.calls, calls)
            self.assertEqual((run / 'agent2/spec_round2.json').read_bytes(), spec)
            all_resources = sorted((Path(__file__).resolve().parents[1] /
                                'arifact/agent/Agent1_ReqGen/prompt').glob('*'))
            for path in paths:
                from Carina_B.arifact.agent.Agent1_ReqGen.agent import PROMPT1, SCHEMA1
                used = [PROMPT1, SCHEMA1] if path.name == 'req_round1.json' else all_resources
                result = validate_checkpoint(run, path, used)
                self.assertEqual(result['original_requirement'], sample.description)
                self.assertIs(result['correctness'], False)
                self.assertEqual(result['requirement'], client.requirement)
            with config_scope(RunConfig(req_round2_enabled=True, reuse_cache=True)):
                run_stage('agent2', sample, run, client)
            self.assertEqual(client.calls, calls)
            self.assertNotIn('correctness', json.dumps(client.calls))

    def test_new_requirement_invalidates_old_public_downstream_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            self.assertTrue((run / 'agent2/verification.rs').is_file())
            client.model = 'changed-model'
            client.requirement += ' Preserve the stated input range.'
            run_stage('agent1', sample, run, client)
            self.assertFalse((run / 'agent2/spec_round2.json').exists())
            self.assertTrue(any((run / '.debug/superseded').iterdir()))

    def test_switching_backend_does_not_reuse_another_backend_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.cache_identity = {'backend': 'kimi', 'model': client.model}
            run_stage('agent1', sample, run, client)
            client.cache_identity = {'backend': 'deepseek', 'model': client.model}
            run_stage('agent1', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2'] * 2)

    def test_failed_generation_does_not_cache_a_successful_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.fail_spec = True
            for _ in range(2):
                with self.assertRaises(LLMError):
                    run_stage('agent2', sample, run, client)
            self.assertEqual(sum(stage == 'agent2-spec-round1' for stage, _ in client.calls), 2)
            self.assertFalse((run / 'agent2/spec_round2.json').exists())
            self.assertEqual(read_json(run / '.debug/stages.json')['agent2']['status'], 'failed')

    def test_failed_second_function_resumes_without_repeating_first_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.fail_function = 'main'
            with self.assertRaises(LLMError):
                run_stage('agent2', sample, run, client)
            self.assertTrue((run / '.debug/spec_functions/solve.json').is_file())
            self.assertTrue((run / 'agent2/spec_round1.json').is_file())
            self.assertFalse((run / '.debug/spec_functions/main.json').exists())
            self.assertFalse((run / 'agent2/spec_round2.json').exists())
            client.fail_function = None
            run_stage('agent2', sample, run, client)
            names = [payload['target']['name'] for stage, payload in client.calls
                     if stage == 'agent2-spec-round2']
            self.assertEqual(names, ['solve', 'main', 'main'])
            self.assertEqual(sum(stage == 'agent2-spec-round1' for stage, _ in client.calls), 1)
            self.assertEqual([fn['name'] for fn in read_json(run / 'agent2/spec_round2.json')['functions']],
                             ['solve', 'main'])
            unit = (run / 'agent2/verification.rs').read_text()
            self.assertIn('requires 0 <= x < 10, ensures result == x + 1,', unit)
            main = next(group for group in read_json(run / 'agent2/spec_round2.json')['functions']
                        if group['name'] == 'main')
            self.assertEqual(main['contract'], '')
            self.assertTrue(main['unbound'])

    def test_binding_failure_saves_spec_and_mapping_before_retrying(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.fail_spec_round2 = True
            with self.assertRaises(LLMError):
                run_stage('agent2', sample, run, client)
            first = read_json(run / 'agent2/spec_round1.json')
            self.assertTrue(first['spec'].strip())
            self.assertEqual(first, recorded_abstract_spec(
                'pub open spec fn successor(x: int) -> int { x + 1 }',
                'requires 0 <= x < 10, ensures result == x + 1,'))
            self.assertFalse((run / 'agent2/spec_round2.json').exists())
            self.assertFalse((run / 'agent2/verification.rs').exists())
            client.fail_spec_round2 = False
            result = run_stage('agent2', sample, run, client)
            self.assertEqual(sum(stage == 'agent2-spec-round1' for stage, _ in client.calls), 1)
            self.assertEqual([item['spec'] for item in result['functions']], [first['spec']] * 2)
            self.assertEqual(read_json(run / 'agent2/spec_round1.json'), first)
            requests = [payload for stage, payload in client.calls if stage == 'agent2-spec-round2']
            self.assertEqual(len(requests), 3)
            self.assertTrue(all(payload['concept_mapping'] == first['concept_mapping']
                                for payload in requests))
            self.assertEqual([item['concept_mapping'] for item in result['functions']],
                             [first['concept_mapping']] * 2)
            self.assertEqual(read_json(run / 'agent2/spec_round2.json'), result)

    def test_missing_mathematical_specification_regenerates_and_rebinds_the_aggregate(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            original = run_stage('agent2', sample, run, client)
            (run / 'agent2/spec_round1.json').unlink()
            replacement = 'pub open spec fn expected_successor(value: int) -> int { value + 1 }'
            client.specs['solve'] = {
                'spec': replacement,
                'contract': ('requires 0 <= x < 10, '
                             'ensures result as int == _carina_spec_solve::expected_successor(x as int),'),
                'attributes': [],
            }
            result = run_stage('agent2', sample, run, client)
            self.assertNotEqual(original['functions'][0]['spec'], replacement)
            self.assertEqual(read_json(run / 'agent2/spec_round1.json'),
                             recorded_abstract_spec(replacement, client.specs['solve']['contract']))
            self.assertEqual([item['spec'] for item in result['functions']], [replacement] * 2)
            self.assertEqual(read_json(run / 'agent2/spec_round2.json'), result)
            first_calls = [payload for stage, payload in client.calls if stage == 'agent2-spec-round1']
            binding_calls = [payload for stage, payload in client.calls if stage == 'agent2-spec-round2']
            self.assertEqual(len(first_calls), 2)
            self.assertEqual(len(binding_calls), 4)
            self.assertEqual([payload['spec'] for payload in binding_calls[-2:]], [replacement] * 2)
            self.assertIn(client.specs['solve']['contract'], (run / 'agent2/verification.rs').read_text())

    def test_binding_prompt_change_reuses_completed_mathematical_specification(self):
        from Carina_B.arifact.agent.Agent2_SpecGen import agent as spec_agent
        from Carina_B.carina_b import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample, run = self.fixture(root)
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            prompts = root / 'spec-prompts'
            shutil.copytree(spec_agent.PROMPT1.parent, prompts)
            original_resources = pipeline.resources

            def resources(name):
                return sorted(prompts.glob('*')) if name == 'Agent2_SpecGen' else original_resources(name)

            with patch.multiple(spec_agent, PROMPT1=prompts / spec_agent.PROMPT1.name,
                                PROMPT2=prompts / spec_agent.PROMPT2.name,
                                SCHEMA1=prompts / spec_agent.SCHEMA1.name,
                                SCHEMA2=prompts / spec_agent.SCHEMA2.name), \
                    patch.object(pipeline, 'resources', side_effect=resources):
                run_stage('agent2', sample, run, client)
                first = (run / 'agent2/spec_round1.json').read_bytes()
                prompt = prompts / spec_agent.PROMPT2.name
                prompt.write_text(prompt.read_text() + '\nClarify the function binding.\n')
                with config_scope(RunConfig(req_round2_enabled=True, reuse_cache=True)):
                    run_stage('agent2', sample, run, client)
            self.assertEqual((run / 'agent2/spec_round1.json').read_bytes(), first)
            self.assertEqual(sum(stage == 'agent2-spec-round1' for stage, _ in client.calls), 1)
            self.assertEqual(sum(stage == 'agent2-spec-round2' for stage, _ in client.calls), 4)

    def test_spec_rounds_use_source_targets_without_reqgen_variable_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.functions = [{
                'name': 'main', 'signature': 'fn main(old_parameter: i64)',
                'description': 'LEGACY-DESCRIPTION',
                'variable_mapping': [{'concept': 'LEGACY-CONCEPT', 'binding': 'LEGACY-BINDING'}],
            }]
            run_stage('agent1', sample, run, client)
            result = run_stage('agent2', sample, run, client)
            first = read_json(run / 'agent2/spec_round1.json')
            requests = [(stage, payload) for stage, payload in client.calls if stage.startswith('agent2-')]
            self.assertEqual(requests[0], ('agent2-spec-round1', {'requirement': client.requirement}))
            self.assertEqual([item['name'] for item in result['functions']], ['solve', 'main'])
            for _, payload in requests[1:]:
                self.assertEqual(set(payload),
                                 {'requirement', 'source', 'target', 'spec', 'contract',
                                  'concept_mapping', 'attributes', 'spec_namespace', 'sites', 'goals'})
                self.assertEqual(payload['source'], '\n'.join(
                    str(number) + ' | ' + line for number, line in enumerate(sample.code.splitlines(), 1)))
                self.assertEqual(payload['spec'], first['spec'])
                self.assertEqual(payload['concept_mapping'], first['concept_mapping'])
                from Carina_B.carina_b.spec_bindings import specification_goals
                self.assertEqual(payload['goals'], specification_goals(first))
                self.assertEqual(set(payload['target']), {'name', 'signature'})
            self.assertEqual(requests[-1][1]['target'], {'name': 'main', 'signature': 'fn main()'})
            self.assertNotIn('LEGACY-', json.dumps(requests))
            self.assertNotIn('sample_id', json.dumps(requests))
            self.assertNotIn('correctness', json.dumps(requests))

    def test_old_single_request_specification_checkpoints_are_not_reused(self):
        from Carina_B.carina_b.pipeline import resources

        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            req = read_json(run / 'agent1/req.json')
            old_group = {'name': 'solve', 'spec': 'pub open spec fn old_protocol() -> int { 99 }',
                         'contract': 'ensures result == 99,', 'attributes': []}
            identity = {'model': client.model}
            checkpoint(run, run / '.debug/spec_functions/solve.json', {
                'sample_id': req['sample_id'], 'requirement': req['requirement'],
                'function': req['functions'][0], 'llm': identity,
            }, lambda: old_group, resources('Agent2_SpecGen'))
            checkpoint(run, run / 'agent2/spec.json', {
                'requirement': {key: value for key, value in req.items()
                                if key not in {'original_requirement', 'correctness'}}, 'llm': identity,
            }, lambda: {'functions': [old_group]}, resources('Agent2_SpecGen'))
            result = run_stage('agent2', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls if stage.startswith('agent2-')],
                             ['agent2-spec-round1', 'agent2-spec-round2', 'agent2-spec-round2'])
            self.assertEqual([item['spec'] for item in result['functions']],
                             [read_json(run / 'agent2/spec_round1.json')['spec']] * 2)
            self.assertNotIn('old_protocol', (run / 'agent2/verification.rs').read_text())

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_empty_contracts_keep_unused_math_and_submit_its_real_diagnostic_to_verus(self):
        for contract in ('', '// requires valid input; ensures the specified output.\n'
                             '/* requires and ensures here are explanatory comments. */'):
            with self.subTest(contract=contract), tempfile.TemporaryDirectory() as tmp:
                sample, run = self.fixture(Path(tmp))
                client = RecordedClient()
                client.specs = {
                    'solve': {'spec': 'spec fn expected_output(x: int) -> int { missing_spec_helper(x) }',
                              'contract': contract, 'attributes': []},
                    'main': {'spec': '', 'contract': contract, 'attributes': []},
                }
                result = run_pipeline(sample, run, client)
                verification = result['verification']
                # No mathematical definition is deleted before proof generation.
                # Verus therefore reports the unresolved helper honestly.
                self.assertEqual(verification['status'], 'spec_error')
                self.assertEqual(result['run_status'], 'complete')
                self.assertEqual(verification['execution_status'], 'complete')
                self.assertEqual(verification['verification_outcome'], 'inconclusive')
                self.assertIsNone(verification['proven'])
                self.assertTrue(verification['command'])
                self.assertIn('missing_spec_helper', (run / 'agent2/verification.log').read_text())
                unit = (run / 'agent2/verification.rs').read_text()
                self.assertIn('{ x + 1 }', unit)
                self.assertIn('missing_spec_helper', unit)
                self.assertIn(client.specs['solve']['spec'], unit)
                self.assertIn(contract, unit)
                saved = read_json(run / 'agent2/spec_round2.json')['functions']
                self.assertEqual([mask_source(fn['contract']).strip() for fn in saved], ['', ''])
                self.assertEqual(verification['contracted_functions'], [])
                self.assertEqual(verification['scope'], 'source_and_spec')
                self.assertFalse(verification['whole_program_requirement_proved'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_verus_success_without_contracts_does_not_claim_requirement_proved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'sample.json'
            # An isolated successor specification does not constrain this
            # identity implementation, even when Verus accepts the whole unit.
            path.write_text(json.dumps({'description': 'For 0<=x<10, return x+1.',
                                        'code': 'fn solve(x: i32) -> i32 { x }\nfn main() {}',
                                        'correctness': False}))
            sample, run = load_sample(path), root / 'run1'
            client = RecordedClient()
            client.specs = {
                'solve': {'spec': 'spec fn expected_output(x: int) -> int { x + 1 }',
                          'contract': '', 'attributes': []},
                'main': {'spec': '', 'contract': '', 'attributes': []},
            }
            result = run_pipeline(sample, run, client)
            verification = result['verification']
            self.assertEqual(verification['status'], 'partial',
                             (run / 'agent2/verification.log').read_text())
            self.assertEqual(verification['contracted_functions'], [])
            self.assertEqual(verification['verification_outcome'], 'inconclusive')
            self.assertFalse(verification['binding_coverage']['complete'])
            self.assertFalse(verification['whole_program_requirement_proved'])
            self.assertFalse(verification['program_proved'])
            self.assertIn(sample.code, (run / 'agent2/verification.rs').read_text())


if __name__ == '__main__':
    unittest.main()
