from pathlib import Path
import os, sys, tempfile, unittest
from unittest.mock import patch
folder=Path(__file__).resolve().parents[1]/"runner/checkout-fixture"
with patch.object(sys,"path",[str(folder),*sys.path]):
    import scoped_edit as e

class ScopedRustEdit(unittest.TestCase):
    def test_fixed_sequence_and_escape_rejections(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"candidate"; path.write_text(e.SEED["src/main.rs"])
            link=Path(root)/"link";link.symlink_to(path)
            with self.assertRaises(OSError):
                os.open(link,os.O_RDWR|os.O_NOFOLLOW)
            with path.open("r+b") as f:
                for name,args in [("repair_fixture",{}),("../outside",{}),("break_fixture",{"path":"/outside"})]:
                    with self.assertRaises(ValueError):e.edit(f.fileno(),name,args)
                link.unlink();os.link(path,link)
                with self.assertRaises(ValueError):e.edit(f.fileno(),"break_fixture",{})
                link.unlink()
                e.edit(f.fileno(),"break_fixture",{})
                self.assertEqual(path.read_text(),e.BROKEN)
                with self.assertRaises(ValueError):e.edit(f.fileno(),"break_fixture",{})
                e.edit(f.fileno(),"repair_fixture",{})
                self.assertEqual(path.read_text(),e.FINAL)
