import base64
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runner/split-fixture"))
import sealed_return as s

class SealedReturn(unittest.TestCase):
    def test_wrong_recipient_identity_expiry_corruption_and_replay(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);private=path/"key";pub=path/"pub"
            subprocess.run(["openssl","genpkey","-algorithm","RSA","-pkeyopt","rsa_keygen_bits:2048","-out",private],
                           check=True,stderr=subprocess.DEVNULL)
            subprocess.run(["openssl","pkey","-in",private,"-pubout","-out",pub],check=True)
            op,job,pod=[str(uuid4()) for _ in range(3)]
            from uuid import UUID
            raw=b"ARC1"+UUID(op).bytes+UUID(pod).bytes+b'{"verdict":"passed"}'
            wire=subprocess.run(["openssl","pkeyutl","-encrypt","-pubin","-inkey",pub,*s.OPTIONS],
                                input=raw,stdout=subprocess.PIPE,check=True).stdout
            frame={"ciphertext":base64.b64encode(wire).decode()}
            db=sqlite3.connect(path/"state")
            s.admit(db,op,time.time()+60);s.bind(db,op,job,pod)
            with self.assertRaises(ValueError):s.bind(db,op,job,pod)
            with self.assertRaises(ValueError):s.receive(db,private,op,job,str(uuid4()),frame)
            with self.assertRaises(ValueError):s.receive(db,pub,op,job,pod,frame)
            bad=bytearray(wire);bad[8]^=1
            with self.assertRaises(ValueError):s.receive(db,private,op,job,pod,{"ciphertext":base64.b64encode(bad).decode()})
            with self.assertRaises(ValueError):s.receive(db,private,op,job,pod,{"ciphertext":"A"*8192})
            received=s.receive(db,private,op,job,pod,frame)
            self.assertNotEqual(received,b"def sample():\n    return 2\n")
            db.close();db=sqlite3.connect(path/"state")
            with self.assertRaises(ValueError):s.receive(db,private,op,job,pod,frame)
            other=str(uuid4());s.admit(db,other,time.time()+30);s.bind(db,other,job,pod)
            with self.assertRaises(ValueError):s.receive(db,private,other,job,pod,frame)
            db.execute("UPDATE admission SET expires=0 WHERE op=?",(other,));db.commit()
            with self.assertRaises(ValueError):s.receive(db,private,other,job,pod,frame)
            db.close()
