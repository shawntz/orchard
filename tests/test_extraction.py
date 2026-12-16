"""Methods & statistics extraction with a fake Claude client (no network, synthetic text only)."""
import json, os, tempfile, threading, unittest, urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchard import extraction
from orchard.server import make_server
from orchard.service import Service, Conflict
from tests.test_workflow import MockProvider, MockPdfSource, record

PAPER = """Concealed identity and the pupil (synthetic fixture)
Abstract
We measured pupil size while participants concealed recognition of familiar faces.
2 Method
2.1 Participants
Thirty-two adults took part. Two participants were excluded because more than 30% of their pupil samples were missing.
2.4 Pupil preprocessing
Pupil size was recorded from the left eye with an EyeLink 1000 at 500 Hz. Blinks were detected with the EyeLink parser and linearly inter-
polated from 100 ms before to 100 ms after each blink. The signal was low-pass filtered at 10 Hz and downsampled to 50 Hz. Pupil size was
baseline-corrected by subtracting the mean of the 500 ms before face onset.
3 Results
Pupils dilated more for concealed than for unfamiliar faces, t(29) = 3.42, p = .002, d = 0.62.
""" + 'Filler sentence about the discussion of results and limitations. ' * 60

RESULT = {
    'methods': [
        {'topic': 'blinks_artifacts', 'step': 'Blink interpolation', 'note': '',
         'quotes': [{'quote': 'Blinks were detected with the EyeLink parser and linearly interpolated from 100 ms before to 100 ms after each blink.', 'section': '2.4 Pupil preprocessing'}]},
        {'topic': 'baseline_correction', 'step': 'Baseline correction', 'note': '',
         'quotes': [{'quote': 'Pupil size was baseline-corrected by subtracting the mean of the 500 ms before face onset.', 'section': '2.4 Pupil preprocessing'}]},
        {'topic': 'filtering_smoothing', 'step': 'Filtering', 'note': 'Filter type not given.',
         'quotes': [{'quote': 'The signal was smoothed with a Butterworth filter.', 'section': '2.4 Pupil preprocessing'}]},
    ],
    'methods_checklist': [{'topic': t, 'status': 'reported' if t != 'gaze_luminance' else 'not_reported', 'explanation': 'x'}
                          for t in extraction.TOPICS if t not in ('other', 'software')],
    'results': [{'comparison': 'Concealed vs unfamiliar faces', 'pupil_measure': 'Baseline-corrected pupil size', 'finding': 'Larger dilation for concealed faces',
                 'reported_numbers': ['t(29) = 3.42', 'p = .002', 'd = 0.62', 'η² = .27'], 'note': '',
                 'quotes': [{'quote': 'Pupils dilated more for concealed than for unfamiliar faces, t(29) = 3.42, p = .002, d = 0.62.', 'section': '3 Results'}]}],
    'results_missing_or_unclear': [{'issue': 'No time course statistics', 'detail': 'Only a mean effect is reported.'}],
    'text_problems': [],
}


def message(result=RESULT, stop_reason='end_turn', model='claude-opus-5-5', usage=None):
    usage = usage or SimpleNamespace(input_tokens=12000, output_tokens=3000, cache_creation_input_tokens=0, cache_read_input_tokens=0, iterations=None)
    return SimpleNamespace(content=[SimpleNamespace(type='thinking', thinking=''), SimpleNamespace(type='text', text=json.dumps(result))],
                           stop_reason=stop_reason, stop_details=None, model=model, usage=usage, _request_id='req_test123')


class FakeClaude:
    def __init__(self, reply):
        self.reply, self.calls = reply, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def stream(self, **params):
        self.calls.append(params)
        reply = self.reply

        class Stream:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def get_final_message(s):
                if isinstance(reply, Exception): raise reply
                return reply
        return Stream()


class Extraction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.path = Path(self.tmp.name) / 'orchard.sqlite3'
        self.s = Service(self.path, MockProvider(), pdf_source=MockPdfSource())
        self.s.import_records('synthetic.json', [record()])
        self.pid = self.s.listing()['items'][0]['id']
        self.s.import_fulltext(self.pid, PAPER, 'Synthetic test text')
        self.fake = FakeClaude(message()); self.s.claude_client = self.fake

    def tearDown(self): self.s.close(); self.tmp.cleanup()

    def approve(self, decision='include'):
        self.s.save_criteria('Pupil task', 'No pupil data')
        rev = self.s.require('papers', self.pid)['revision']
        self.s.screen(self.pid, 'fulltext', decision, reason='x' if decision == 'exclude' else '', revision=rev)

    def test_requires_approval(self):
        with self.assertRaisesRegex(ValueError, 'Approve this paper first'):
            extraction.start(self.s, self.pid, background=False)
        self.approve('exclude')
        with self.assertRaisesRegex(ValueError, 'Approve'):
            extraction.start(self.s, self.pid, background=False)
        self.assertEqual(self.fake.calls, [])

    def test_completed_run_saves_model_usage_cost_and_checks(self):
        self.approve()
        run = extraction.start(self.s, self.pid, background=False)
        self.assertEqual(run['status'], 'completed', run['error'])
        call = self.fake.calls[0]
        self.assertEqual(call['model'], 'claude-opus-5-5')
        self.assertEqual(call['output_config']['format']['type'], 'json_schema')
        self.assertEqual(call['fallbacks'], 'default'); self.assertIn(extraction.FALLBACK_BETA, call['betas'])
        self.assertIn('2.4 Pupil preprocessing', call['messages'][0]['content'])
        self.assertEqual((run['served_model'], run['input_tokens'], run['output_tokens'], run['request_id']), ('claude-opus-5-5', 12000, 3000, 'req_test123'))
        self.assertAlmostEqual(run['cost_usd'], (12000 * 4 + 3000 * 20) / 1e6)
        self.assertEqual(run['pricing']['models']['claude-opus-5-5']['input'], 4.0)
        self.assertEqual(run['approval']['basis'], 'paper_screening')
        methods = run['checks']['methods']
        self.assertEqual(methods[0]['quotes'][0]['status'], 'normalized')  # line-break hyphen in the source
        self.assertEqual(methods[0]['quotes'][0]['heading'], '2.4 Pupil preprocessing')
        self.assertEqual(methods[1]['quotes'][0]['status'], 'normalized')
        self.assertEqual(methods[2]['quotes'][0]['status'], 'not_found')
        row = run['checks']['results'][0]
        self.assertEqual(row['quotes'][0]['status'], 'exact')
        self.assertEqual(row['quotes'][0]['heading'], '3 Results')
        self.assertEqual(row['numbers'], ['in_quote', 'in_quote', 'in_quote', 'not_found'])
        quote = row['quotes'][0]
        self.assertEqual(PAPER[quote['start']:quote['end']], RESULT['results'][0]['quotes'][0]['quote'])
        summary = run['summary']
        self.assertEqual(summary['quote_status']['not_found'], 1)
        self.assertEqual(summary['checklist_topics_missing'], ['software'])
        events = [e['event'] for e in self.s.db.rows('SELECT event FROM audit WHERE entity_id=?', (run['id'],))]
        self.assertEqual(events, ['extraction_queued', 'extraction_completed'])
        paper = self.s.paper(self.pid)
        self.assertEqual(paper['extraction']['runs'][0]['id'], run['id'])
        self.assertIn('extractions', self.s.export())

    def test_medium_and_high_runs_share_prompt_and_text_and_are_both_kept(self):
        self.approve()
        self.assertEqual(extraction.configuration(self.s)['efforts'], ['medium', 'high'])
        high = extraction.start(self.s, self.pid, background=False)
        self.fake.reply = message(usage=SimpleNamespace(input_tokens=12000, output_tokens=1500, cache_creation_input_tokens=0, cache_read_input_tokens=0, iterations=None))
        medium = extraction.start(self.s, self.pid, high['fulltext_id'], effort='Medium', background=False)
        self.assertEqual((high['effort'], medium['effort']), ('high', 'medium'))
        self.assertEqual((medium['status'], medium['model'], medium['fulltext_sha256'], medium['prompt_version']),
                         ('completed', 'claude-opus-5-5', high['fulltext_sha256'], high['prompt_version']))
        self.assertAlmostEqual(medium['cost_usd'], (12000 * 4 + 1500 * 20) / 1e6)
        first, second = self.fake.calls
        self.assertEqual((first['output_config']['effort'], second['output_config']['effort']), ('high', 'medium'))
        strip = lambda c: {**c, 'output_config': {**c['output_config'], 'effort': None}}
        self.assertEqual(strip(first), strip(second))  # only the effort differs
        self.assertEqual(medium['checks']['summary'], high['checks']['summary'])
        runs = self.s.paper(self.pid)['extraction']['runs']
        self.assertEqual([(r['id'], r['effort']) for r in runs], [(medium['id'], 'medium'), (high['id'], 'high')])
        self.assertEqual(extraction.get(self.s, high['id'])['cost_usd'], high['cost_usd'])
        done = self.s.db.one("SELECT detail FROM audit WHERE entity_id=? AND event='extraction_completed'", (medium['id'],))
        self.assertEqual({k: json.loads(done['detail'])[k] for k in ('model', 'effort')}, {'model': 'claude-opus-5-5', 'effort': 'medium'})
        with self.assertRaisesRegex(ValueError, 'Effort must be one of: medium, high'):
            extraction.start(self.s, self.pid, effort='max', background=False)
        self.assertEqual(len(self.fake.calls), 2)
        with mock.patch.dict(os.environ, {'ORCHARD_EXTRACTION_EFFORT': 'xhigh'}):
            self.assertEqual(extraction.configuration(self.s)['efforts'], ['medium', 'high', 'xhigh'])

    def test_sonnet_medium_run_uses_same_prompt_and_checks_as_opus_medium(self):
        self.approve()
        config = extraction.configuration(self.s)
        self.assertEqual(config['model'], 'claude-opus-5-5')  # default unchanged
        self.assertEqual([m['id'] for m in config['models']], ['claude-opus-5-5', 'claude-sonnet-5-5'])
        self.assertEqual(config['models'][1]['price_per_mtok']['input'], 2.0)
        opus = extraction.start(self.s, self.pid, effort='medium', background=False)
        self.fake.reply = message(model='claude-sonnet-5-5', usage=SimpleNamespace(input_tokens=12000, output_tokens=2500, cache_creation_input_tokens=0,
                                                                                   cache_read_input_tokens=0, iterations=None))
        sonnet = extraction.start(self.s, self.pid, opus['fulltext_id'], effort='medium', model='claude-sonnet-5-5', background=False)
        self.assertEqual((opus['model'], sonnet['model'], sonnet['served_model'], sonnet['effort']), ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-sonnet-5-5', 'medium'))
        self.assertEqual((sonnet['status'], sonnet['fulltext_sha256'], sonnet['prompt_version']), ('completed', opus['fulltext_sha256'], opus['prompt_version']))
        self.assertEqual((sonnet['input_tokens'], sonnet['output_tokens']), (12000, 2500))
        self.assertAlmostEqual(sonnet['cost_usd'], (12000 * 2 + 2500 * 10) / 1e6)
        self.assertEqual(sonnet['pricing']['models'], {'claude-sonnet-5-5': {'input': 2.0, 'output': 10.0, 'cache_write': 2.5, 'cache_read': 0.1}})
        first, second = self.fake.calls
        self.assertEqual(second['model'], 'claude-sonnet-5-5')
        self.assertEqual({**first, 'model': None}, {**second, 'model': None})  # only the model differs
        self.assertEqual(sonnet['checks']['summary'], opus['checks']['summary'])
        runs = self.s.paper(self.pid)['extraction']['runs']
        self.assertEqual([(r['model'], r['effort']) for r in runs], [('claude-sonnet-5-5', 'medium'), ('claude-opus-5-5', 'medium')])
        for event in ('extraction_queued', 'extraction_completed'):
            detail = json.loads(self.s.db.one('SELECT detail FROM audit WHERE entity_id=? AND event=?', (sonnet['id'], event))['detail'])
            self.assertEqual((detail['model'], detail['effort']), ('claude-sonnet-5-5', 'medium'))
        with self.assertRaisesRegex(ValueError, 'Model must be one of: claude-opus-5-5, claude-sonnet-5-5'):
            extraction.start(self.s, self.pid, model='claude-fable-5-2', background=False)
        self.assertEqual(len(self.fake.calls), 2)
        with mock.patch.dict(os.environ, {'ORCHARD_EXTRACTION_MODEL': 'claude-opus-5'}):
            self.assertEqual([m['id'] for m in extraction.configuration(self.s)['models']], ['claude-opus-5', 'claude-opus-5-5', 'claude-sonnet-5-5'])

    def test_refusal_and_cutoff_are_failures_with_usage_kept(self):
        self.approve()
        self.fake.reply = message(stop_reason='refusal')
        run = extraction.start(self.s, self.pid, background=False)
        self.assertEqual(run['status'], 'failed'); self.assertIn('declined', run['error']); self.assertIsNone(run['result'])
        self.assertEqual(run['input_tokens'], 12000)
        self.fake.reply = message(stop_reason='max_tokens')
        run = extraction.start(self.s, self.pid, background=False)
        self.assertEqual(run['status'], 'failed'); self.assertIn('cut off', run['error'])

    def test_fallback_iterations_are_priced_per_model(self):
        self.approve()
        it = lambda t, m, i, o: SimpleNamespace(type=t, model=m, input_tokens=i, output_tokens=o, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=500, cache_creation_input_tokens=0, cache_read_input_tokens=0,
                                iterations=[it('message', None, 1000, 10), it('fallback_message', 'claude-opus-5', 1000, 500)])
        self.fake.reply = message(model='claude-opus-5', usage=usage)
        run = extraction.start(self.s, self.pid, background=False)
        self.assertEqual(run['served_model'], 'claude-opus-5')
        self.assertEqual((run['input_tokens'], run['output_tokens']), (2000, 510))
        self.assertAlmostEqual(run['cost_usd'], (1000 * 4 + 10 * 20 + 1000 * 5 + 500 * 25) / 1e6)

    def test_api_error_is_recorded(self):
        self.approve()
        self.fake.reply = RuntimeError('boom')
        run = extraction.start(self.s, self.pid, background=False)
        self.assertEqual((run['status'], run['error']), ('failed', 'boom'))

    def test_repository_project_include_approves_linked_paper(self):
        with self.s.db.connect() as c:
            c.execute("INSERT INTO sweep_projects(id,repository,external_id,url,title) VALUES('proj','osf','abcde','https://osf.io/abcde/','Concealed faces data')")
            c.execute("INSERT INTO project_papers(id,project_id,paper_id,status,created) VALUES('l1','proj',?,'confirmed','2026-01-01')", (self.pid,))
            c.execute("INSERT INTO project_decisions(id,project_id,version,decision,reason,reviewer,created) VALUES('d1','proj',1,'include','fits','Ashna','2026-01-01')")
        approved = extraction.approval(self.s, [self.pid])
        self.assertEqual((approved['basis'], approved['reviewer']), ('repository_project', 'Ashna'))
        self.assertEqual(extraction.start(self.s, self.pid, background=False)['status'], 'completed')

    def test_text_choice_and_guards(self):
        self.approve()
        self.s.import_fulltext(self.pid, 'Abstract only. ' * 20, 'Abstract')
        short = next(t for t in self.s.paper(self.pid)['extraction']['texts'] if t['origin'] == 'Abstract')
        self.assertEqual(self.s.paper(self.pid)['extraction']['texts'][0]['origin'], 'Synthetic test text')  # longest first
        with self.assertRaisesRegex(ValueError, 'only 40 words'):
            extraction.start(self.s, self.pid, short['id'], background=False)
        with self.assertRaises(KeyError):
            extraction.start(self.s, self.pid, 'not-a-text', background=False)
        with self.s.db.connect() as c:
            c.execute("INSERT INTO extractions(id,paper_id,status,prompt_version,model,created) VALUES('busy',?,'running','p','m','t')", (self.pid,))
        with self.assertRaises(Conflict):
            extraction.start(self.s, self.pid, background=False)

    def test_unconfigured_server_explains_setup(self):
        self.approve()
        self.s.claude_client = None
        with mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': ''}):
            config = extraction.configuration(self.s)
            self.assertFalse(config['configured'])
            self.assertTrue(any('ANTHROPIC_API_KEY' in p for p in config['problems']))
            with self.assertRaisesRegex(ValueError, 'not set up'):
                extraction.start(self.s, self.pid, background=False)
        with mock.patch.dict(os.environ, {'ORCHARD_EXTRACTION_MODEL': 'claude-sonnet-5-5', 'ORCHARD_EXTRACTION_EFFORT': 'bogus'}):
            self.assertEqual(extraction.settings(), {'model': 'claude-sonnet-5-5', 'effort': 'high'})

    def test_restart_marks_running_runs_interrupted(self):
        with self.s.db.connect() as c:
            c.execute("INSERT INTO extractions(id,paper_id,status,prompt_version,model,created) VALUES('r1',?,'running','p','m','t')", (self.pid,))
        self.s.close()
        self.s = Service(self.path, MockProvider(), pdf_source=MockPdfSource())
        self.assertEqual(extraction.get(self.s, 'r1')['status'], 'interrupted')

    def test_http_endpoints(self):
        self.approve()
        server = make_server(self.s, 0); threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            for body in ({'id': self.pid}, {'id': self.pid, 'model': 'claude-sonnet-5-5', 'effort': 'medium'}):
                req = urllib.request.Request(base + '/api/extract', json.dumps(body).encode(), {'Content-Type': 'application/json'})
                with urllib.request.urlopen(req) as r: run = json.load(r)
                for _ in range(100):
                    with urllib.request.urlopen(base + '/api/extractions/' + run['id']) as r: run = json.load(r)
                    if run['status'] not in ('queued', 'running'): break
                    threading.Event().wait(0.05)
                self.assertEqual(run['status'], 'completed')
                self.assertEqual(run['model'], body.get('model', 'claude-opus-5-5'))
        finally:
            server.shutdown(); server.server_close()


if __name__ == '__main__':
    unittest.main()
