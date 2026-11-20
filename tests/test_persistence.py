"""Exercise desktop status polling and interrupted atomic publication."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from manju_agent import util
from test_pipeline import temporary_workspace


class PersistenceTests(unittest.TestCase):
    def test_concurrent_writers_and_polling_never_publish_partial_json(self):
        with temporary_workspace() as folder:
            path=Path(folder)/"project.json"
            util.write_json(path,{"writer":0,"sequence":0,"payload":"0"*4096})
            done=threading.Event();observations=[]
            def reader():
                while not done.is_set():
                    value=util.read_json(path)
                    self.assertEqual(value["payload"],str(value["writer"])*4096)
                    observations.append(value)
            def writer(number):
                for sequence in range(30):
                    util.write_json(path,{"writer":number,"sequence":sequence,"payload":str(number)*4096})
            with ThreadPoolExecutor(max_workers=5) as pool:
                reading=pool.submit(reader)
                try:
                    for future in [pool.submit(writer,number) for number in range(1,5)]:future.result()
                finally:done.set()
                reading.result()
            self.assertTrue(observations)
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_brief_windows_read_handle_retries_same_payload(self):
        with temporary_workspace() as folder:
            path=Path(folder)/"project.json";util.write_json(path,{"state":"old"})
            replace=util.os.replace;attempts=[]
            def held(source,target):
                attempts.append(source)
                if len(attempts)<3:
                    error=PermissionError("injected reader handle");error.winerror=32;raise error
                replace(source,target)
            with patch.object(util.os,"replace",side_effect=held),patch.object(util.time,"sleep"):
                util.write_json(path,{"state":"paused"})
            self.assertEqual(util.read_json(path),{"state":"paused"})
            self.assertEqual(len(set(attempts)),1)

    def test_permanent_failure_keeps_previous_document_and_cleans_owned_temp(self):
        with temporary_workspace() as folder:
            path=Path(folder)/"project.json";util.write_json(path,{"state":"old"})
            with patch.object(util.os,"replace",side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):util.write_json(path,{"state":"new"})
            self.assertEqual(util.read_json(path),{"state":"old"})
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_status_reader_waits_for_brief_atomic_replace(self):
        with temporary_workspace() as folder:
            path=Path(folder)/"project.json";util.write_json(path,{"state":"complete"})
            original=Path.read_text;attempts=[]
            def reading(target,*args,**kwargs):
                attempts.append(target)
                if len(attempts)<3:raise PermissionError(13,"injected replace in progress")
                return original(target,*args,**kwargs)
            with patch.object(Path,"read_text",reading),patch.object(util.time,"sleep"):
                self.assertEqual(util.read_json(path),{"state":"complete"})
            self.assertEqual(len(attempts),3)


if __name__=="__main__":unittest.main()
