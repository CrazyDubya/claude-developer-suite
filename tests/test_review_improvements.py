"""Tests for the manifest validator, bridge log redaction and the --no-embeddings switch."""
import ast
import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import typing
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / 'scripts' / 'validate_manifests.py'
BRIDGE = ROOT / 'bridges' / 'telegram' / 'claude-telegram-bridge.py'
WANTED = {'_SECRET_PATTERNS', 'redact_secrets', 'SecretRedactingFilter',
          'embeddings_disabled_by_env_or_args', 'VectorMemory'}


def load_bridge_parts():
    """Exec only the pieces under test; the full bridge needs aiohttp, httpx, psutil."""
    tree = ast.parse(BRIDGE.read_text(encoding='utf-8'))
    nodes = []
    for node in tree.body:
        names = set()
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        if names & WANTED:
            nodes.append(node)
    namespace = {'_re': re, 'logging': logging, 'os': os, 'sys': sys, 'asyncio': asyncio,
                 'logger': logging.getLogger('bridge-test'), 'DatabaseManager': object,
                 'CHROMA_DIR': Path(tempfile.gettempdir())}
    namespace.update({n: getattr(typing, n) for n in ('Optional', 'List', 'Dict', 'Any', 'Tuple')})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BRIDGE), 'exec'), namespace)
    return namespace


class ValidatorTests(unittest.TestCase):
    def run_validator(self, *args):
        return subprocess.run([sys.executable, str(VALIDATOR), *args],
                              capture_output=True, text=True, timeout=60)

    def test_repo_is_clean(self):
        result = self.run_validator('--format', 'json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['errors'], 0)
        self.assertGreaterEqual(report['checked']['skills'], 12)

    def test_detects_bad_manifests_and_exact_pin_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder, body in [('alpha', 'name: alpha\ndescription: fine\n'),
                                 ('beta', 'name: alpha\ndescription: copy\n'),
                                 ('gamma', 'name: gamma\n'),
                                 ('delta', 'name: Delta_Skill\ndescription: x\n')]:
                (root / 'skills' / folder).mkdir(parents=True)
                (root / 'skills' / folder / 'SKILL.md').write_text(f'---\n{body}---\nBody\n')
            (root / 'skills' / 'nofront').mkdir()
            (root / 'skills' / 'nofront' / 'SKILL.md').write_text('# no header\n')
            (root / 'agents' / 'agents').mkdir(parents=True)
            (root / 'agents' / 'agents' / 'a.md').write_text('---\nname: helper\ndescription: "quoted"\n---\n')
            (root / 'requirements').mkdir()
            (root / 'requirements' / 'one.txt').write_text('pyyaml==6.0\nrequests>=2.25\n')
            (root / 'requirements' / 'two.txt').write_text('PyYAML==5.4  # old\nrequests>=2.31\n')
            result = self.run_validator('--root', tmp, '--format', 'json')
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            text = '\n'.join(p['problem'] for p in report['problems'])
            self.assertIn("duplicate name 'alpha'", text)
            self.assertIn("does not match directory 'beta'", text)
            self.assertIn('missing description', text)
            self.assertIn('missing frontmatter', text)
            self.assertIn('not lowercase-hyphenated', text)
            self.assertIn('conflicting pins for pyyaml', text)
            warnings = [p for p in report['problems'] if p['severity'] == 'warning']
            self.assertEqual(len(warnings), 1)
            self.assertIn('requests', warnings[0]['problem'])

    def test_strict_fails_on_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'requirements').mkdir()
            (Path(tmp) / 'requirements' / 'a.txt').write_text('requests>=2.25\n')
            (Path(tmp) / 'requirements' / 'b.txt').write_text('requests>=2.31\n')
            self.assertEqual(self.run_validator('--root', tmp).returncode, 0)
            self.assertEqual(self.run_validator('--root', tmp, '--strict').returncode, 1)


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parts = load_bridge_parts()

    def test_redacts_bot_token_in_api_urls(self):
        token = '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ'
        line = f'HTTP Request: POST https://api.telegram.org/bot{token}/getUpdates "HTTP/1.1 200 OK"'
        cleaned = self.parts['redact_secrets'](line)
        self.assertNotIn(token, cleaned)
        self.assertIn('https://api.telegram.org/bot<redacted>/getUpdates', cleaned)
        self.assertEqual(self.parts['redact_secrets']('nothing secret here'), 'nothing secret here')

    def test_filter_scrubs_formatted_records(self):
        record = logging.LogRecord('httpx', logging.INFO, __file__, 1,
                                   'HTTP Request: GET %s', ('https://api.telegram.org/bot987654321:AAabcdefghijklmnopqrstuvwxyz/x',), None)
        self.assertTrue(self.parts['SecretRedactingFilter']().filter(record))
        self.assertNotIn('AAabcdefghijklmnop', record.getMessage())

    def test_no_embeddings_switch(self):
        check = self.parts['embeddings_disabled_by_env_or_args']
        self.assertTrue(check(['--no-embeddings'], {}))
        self.assertTrue(check([], {'BRIDGE_NO_EMBEDDINGS': 'true'}))
        self.assertFalse(check([], {'BRIDGE_NO_EMBEDDINGS': '0'}))
        self.assertFalse(check([], {}))

    def test_disabled_vector_memory_never_imports_heavy_deps(self):
        memory = self.parts['VectorMemory'](db=None, enabled=False)
        before = {'chromadb', 'sentence_transformers'} & set(sys.modules)
        self.assertFalse(asyncio.run(memory.initialize()))
        self.assertFalse(memory.available)
        self.assertEqual({'chromadb', 'sentence_transformers'} & set(sys.modules), before)


class SkillDBTests(unittest.TestCase):
    def test_connections_wait_for_locks(self):
        sys.path.insert(0, str(ROOT / 'skills' / 'lib'))
        try:
            from skill_db import SkillDB
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'skills.db'
            sqlite3.connect(path).close()
            with SkillDB(str(path)).get_connection() as conn:
                self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 5000)


if __name__ == '__main__':
    unittest.main()
