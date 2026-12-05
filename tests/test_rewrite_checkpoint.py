import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from rewrite_checkpoint import run_module, fingerprint

REQ = ('patched.bin', 'fixups.tsv', 'gates.tsv')

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = 0
        self.identity = {'input': 'one', 'toolchain': 'a'}

    def invoke(self, stage):
        self.calls += 1
        for suffix in REQ + ('sites.tsv',):
            (stage / ('main.' + suffix)).write_bytes(b'abc' if suffix != 'gates.tsv' else b'')

        (stage / "build_src.sha256").write_text("upstream digest")

    def run_one(self, identity=None):
        return run_module(self.root, 'main', identity or self.identity, REQ,
                          self.invoke, resume=True)

    def test_reuse_and_all_sidecars(self):
        p, reused = self.run_one()
        self.assertFalse(reused)
        self.assertIn('sites.tsv', p)
        self.assertIn("build_src.sha256", p)
        (self.root / "build_src.sha256").unlink()
        self.assertTrue(self.run_one()[1])
        self.assertEqual(self.calls, 1)
        self.assertEqual((self.root / "build_src.sha256").read_text(), "upstream digest")

    def test_corruption_forces_rewrite(self):
        self.run_one()
        (self.root / 'main.sites.tsv').write_bytes(b'bad')
        self.assertFalse(self.run_one()[1])
        self.assertEqual(self.calls, 2)

    def test_identity_change_forces_rewrite(self):
        self.run_one()
        self.assertFalse(self.run_one({'input': 'two', 'toolchain': 'a'})[1])

    def test_partial_failure_never_commits(self):
        def fail(stage):
            (stage / 'main.patched.bin').write_bytes(b'incomplete')
            raise RuntimeError('killed')
        with self.assertRaises(RuntimeError):
            run_module(self.root, 'main', self.identity, REQ, fail, resume=True)
        self.assertFalse((self.root / '.main.rewrite-checkpoint.json').exists())
        self.assertFalse((self.root / 'main.patched.bin').exists())
        self.assertFalse(self.run_one()[1])

    def test_profile_change_changes_fingerprint(self):
        p = self.root / 'dm/games/test/patches.py'
        p.parent.mkdir(parents=True)
        p.write_text('A = 1')
        before = fingerprint(self.root, {}, 'python', None)
        p.write_text('A = 2')
        self.assertNotEqual(before, fingerprint(self.root, {}, 'python', None))

if __name__ == '__main__':
    unittest.main()
