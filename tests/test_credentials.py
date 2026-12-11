"""Claude API key entered in the settings page: stored privately, masked, never echoed or exported."""
import json, os, stat, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchard import credentials, extraction
from orchard.server import make_server
from orchard.service import Service
from tests.test_workflow import MockProvider, MockPdfSource

KEY = 'sk-ant-api03-' + 'x' * 40 + 'WXYZ'


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.path = Path(self.tmp.name) / 'orchard.sqlite3'
        self.s = Service(self.path, MockProvider(), pdf_source=MockPdfSource())
        self.env = mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': ''}); self.env.start()

    def tearDown(self): self.env.stop(); self.s.close(); self.tmp.cleanup()

    def test_save_masks_and_stores_privately(self):
        status = credentials.save_anthropic_key(self.s, '  ' + KEY + '\n')['anthropic']
        self.assertEqual((status['configured'], status['source'], status['masked']), (True, 'settings', 'sk-ant-…WXYZ'))
        self.assertNotIn(KEY, json.dumps(status))
        f = Path(self.tmp.name) / credentials.ANTHROPIC_FILE
        self.assertEqual(f.read_text().strip(), KEY)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

    def test_key_never_reaches_database_audit_or_export(self):
        credentials.save_anthropic_key(self.s, KEY)
        credentials.clear_anthropic_key(self.s)
        events = [r['event'] for r in self.s.db.rows('SELECT event FROM audit')]
        self.assertIn('api_key_saved', events); self.assertIn('api_key_removed', events)
        credentials.save_anthropic_key(self.s, KEY)
        self.assertNotIn(KEY, json.dumps(self.s.export(), default=str))
        self.assertNotIn(KEY.encode(), self.path.read_bytes())
        self.assertNotIn(KEY.encode(), self.s.export_zip())

    def test_saved_key_takes_precedence_over_environment_and_clear_falls_back(self):
        with mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-ant-from-environment-0000'}):
            self.assertEqual(credentials.anthropic_key(self.s), ('sk-ant-from-environment-0000', 'environment'))
            credentials.save_anthropic_key(self.s, KEY)
            self.assertEqual(credentials.anthropic_key(self.s), (KEY, 'settings'))
            self.assertTrue(credentials.status(self.s)['anthropic']['environment_set'])
            credentials.clear_anthropic_key(self.s)
            self.assertEqual(credentials.anthropic_key(self.s)[1], 'environment')
        self.assertEqual(credentials.status(self.s)['anthropic'], {'configured': False, 'source': None, 'masked': '', 'saved_in_settings': False, 'environment_set': False})

    def test_rejects_malformed_keys(self):
        for bad in ('', 'short', 'sk-ant-has a space in it 1234567890'):
            with self.assertRaises(ValueError):
                credentials.save_anthropic_key(self.s, bad)
        self.assertFalse((Path(self.tmp.name) / credentials.ANTHROPIC_FILE).exists())

    def test_extraction_uses_saved_key(self):
        self.s.claude_client = None
        made = []
        fake = SimpleNamespace(Anthropic=lambda **kw: made.append(kw) or 'client')
        with mock.patch.dict(sys.modules, {'anthropic': fake}):
            self.assertFalse(extraction.configuration(self.s)['configured'])
            credentials.save_anthropic_key(self.s, KEY)
            self.assertTrue(extraction.configuration(self.s)['configured'])
            self.assertEqual(extraction.client(self.s), 'client')
        self.assertEqual(made[0]['api_key'], KEY)

    def test_http_endpoints_never_return_the_key(self):
        server = make_server(self.s, 0); threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}/api/credentials'
        post = lambda path, body: urllib.request.urlopen(urllib.request.Request(base + path, json.dumps(body).encode(), {'Content-Type': 'application/json'})).read().decode()
        try:
            saved = post('/anthropic', {'key': KEY})
            listed = urllib.request.urlopen(base).read().decode()
            for body in (saved, listed):
                self.assertNotIn(KEY, body); self.assertIn('sk-ant-…WXYZ', body)
            with self.assertRaises(urllib.error.HTTPError) as bad:
                post('/anthropic', {'key': 'nope'})
            self.assertEqual(bad.exception.code, 400)
            self.assertFalse(json.loads(post('/anthropic/clear', {}))['anthropic']['configured'])
        finally:
            server.shutdown(); server.server_close()


if __name__ == '__main__':
    unittest.main()
