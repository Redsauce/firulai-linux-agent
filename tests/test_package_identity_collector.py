import hashlib
import importlib.util
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('collector', ROOT / 'scripts/collect_package_identity.py')
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


class PackageIdentityCollectorTests(unittest.TestCase):
    def test_hashes_bytes_without_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'command'
            content = b'#!/bin/sh\nexit 99\n'
            path.write_bytes(content)
            result = collector.fingerprint(path, dict(bytes=100, deadline=time.monotonic()+5))
            self.assertEqual(result['sha256'], hashlib.sha256(content).hexdigest())
            self.assertEqual(result['size_bytes'], len(content))

    def test_size_time_and_symlink_are_not_partial_proofs(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'command'; path.write_bytes(b'abcd')
            for budget in (dict(bytes=1,deadline=time.monotonic()+5), dict(bytes=100,deadline=0)):
                self.assertNotIn('sha256', collector.fingerprint(path,budget))
            with patch.object(Path, 'is_symlink', return_value=True):
                self.assertEqual(collector.fingerprint(path,dict(bytes=100,deadline=time.monotonic()+5))['error'],
                                 'symlink_not_measured')

    def test_dpkg_binds_exact_source_and_binary_versions(self):
        with patch.object(collector, 'command', return_value='example\t1.2-3+b1\tamd64\tsource-example\t1.2-3\tinstalled\n'):
            result = collector.package_info('example','dpkg')
        self.assertEqual(result['version'], '1.2-3+b1')
        self.assertEqual(result['source_version'], '1.2-3')

    def test_uninstalled_and_ambiguous_packages_fail(self):
        for text in ('example\t1\tamd64\texample\t1\tconfig-files\n', 'one\ntwo\n'):
            with patch.object(collector,'command',return_value=text), self.assertRaises(RuntimeError):
                collector.package_info('example','dpkg')

    def test_pacman_does_not_invent_source_identity(self):
        with patch.object(collector,'command',return_value='Name : example\nVersion : 9.1-2\nArchitecture : x86_64\nURL : https://example.org\n'):
            result = collector.package_info('example','pacman')
        self.assertNotIn('source_package',result)
        self.assertEqual(result['version'],'9.1-2')

    def test_change_during_read_discards_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'command'; path.write_bytes(b'original')
            original = collector.os.fstat
            calls = []
            def changed(fd):
                calls.append(fd)
                value = original(fd)
                if len(calls) == 2:
                    from types import SimpleNamespace
                    return SimpleNamespace(st_dev=value.st_dev,st_ino=value.st_ino,st_size=value.st_size,
                                           st_mtime_ns=value.st_mtime_ns+1,st_ctime_ns=value.st_ctime_ns)
                return value
            with patch.object(collector.os,'fstat',side_effect=changed):
                result = collector.fingerprint(path,dict(bytes=100,deadline=time.monotonic()+5))
            self.assertEqual(result['error'],'file_changed')


if __name__ == '__main__':
    unittest.main()
