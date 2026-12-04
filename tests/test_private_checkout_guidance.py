from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runner/split-fixture"))
from project_guidance import collect

class ProjectGuidance(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.git("init","-q")
        (self.root/"lib").mkdir()
        for name,data in {"AGENTS.md":"root","lib/AGENTS.override.md":"child","lib/AGENTS.md":"fallback","lib/code":"sample"}.items():
            (self.root/name).write_text(data)
        self.pin=self.commit()
    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.root),"-c","user.name=test","-c","user.email=test@localhost",*args])
    def commit(self):
        self.git("add",".");self.git("commit","-qm","fixture")
        return self.git("rev-parse","HEAD").decode().strip()
    def test_only_applicable_pinned_bytes(self):
        (self.root/"AGENTS.override.md").write_text("untracked")
        (self.root/"lib/AGENTS.override.md").write_text("dirty")
        self.assertEqual([r["text"] for r in collect(self.root,self.pin,"lib/code")["files"]],["root","child"])
    def test_symlinks_pin_traversal_and_budgets(self):
        (self.root/"lib/AGENTS.override.md").unlink()
        (self.root/"lib/AGENTS.override.md").symlink_to("/dev/null")
        self.pin=self.commit()
        for rev,target in [(self.pin,"lib/code"),(self.pin,"../code"),("HEAD","lib/code"),("f"*40,"lib/code")]:
            with self.assertRaises(ValueError):collect(self.root,rev,target)
        (self.root/"lib/AGENTS.override.md").unlink()
        (self.root/"AGENTS.md").write_text("a"*8193)
        with self.assertRaises(ValueError):collect(self.root,self.commit(),"lib/code")
