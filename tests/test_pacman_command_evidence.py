import base64
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
import zlib


def test_actual_pacman_collector_binds_compact_observations_to_package():
    source=(Path(__file__).resolve().parents[1]/'firulaiAgent.sh').read_text(encoding='utf8')
    code=source.split("<<'PY_PACMAN_ARTIFACTS'\n",1)[1].split('\nPY_PACMAN_ARTIFACTS',1)[0]
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);package=root/'unseen-1-1';package.mkdir()
        (package/'desc').write_text('%NAME%\nunseen\n\n%VERSION%\n1-1\n\n%ARCH%\nx86_64\n')
        (package/'files').write_text('%FILES%\nusr/bin/unseen\nusr/share/doc/readme\n')
        output=io.StringIO()
        prefix,loop=code.split('for folder in sorted(root.iterdir()):',1)
        ns={}
        with patch.object(sys,'argv',['collector',str(root)]),contextlib.redirect_stdout(output):
            exec(compile(prefix,'pacman-prelude','exec'),ns)
            ns['file_fingerprint']=lambda p:dict(sha256='a'*64,size_bytes=1,mtime_ns=123,resolved_path='/usr/bin/unseen')
            with patch.object(Path,'is_file',return_value=True),patch.object(Path,'is_symlink',return_value=False),patch('os.access',return_value=True):
                exec(compile('for folder in sorted(root.iterdir()):'+loop,'pacman-collector','exec'),ns)
        name,version,source,raw=output.getvalue().strip().split('\t')
        assert (name,version,source)==('unseen','1-1','unseen')
        wire=json.loads(raw)
        observation=json.loads(zlib.decompress(base64.b64decode(wire['payload'])))
        assert observation['architecture']=='x86_64'
        assert observation['source']=='pacman_owned_commands'
        assert base64.b64decode(observation['files'][0]['sha256']).hex()=='a'*64
        assert len(observation['files'])==1
