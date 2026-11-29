"""Fetch pinned official ITU sources and verify Git blob hashes before building."""
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from urllib.request import urlopen


def install(destination):
    manifest=json.loads(Path(__file__).with_name('itur-source.json').read_text())
    root=Path(destination).resolve(); root.mkdir(parents=True,exist_ok=True)
    def download(row):
        relative=PurePosixPath(row['path'])
        if relative.is_absolute() or '..' in relative.parts: raise ValueError('Unsafe source path')
        url='https://raw.githubusercontent.com/'+manifest['repository']+'/'+manifest['commit']+'/'+quote(row['path'])
        for attempt in range(3):
            try:
                with urlopen(url,timeout=60) as response: content=response.read(row['size']+1)
                digest=hashlib.sha1(b'blob '+str(len(content)).encode()+b'\0'+content).hexdigest()
                if len(content)!=row['size'] or digest!=row['sha']: raise ValueError('Source hash mismatch')
                path=root.joinpath(*relative.parts); path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(content)
                return
            except Exception:
                if attempt==2: raise
                time.sleep(0.4*(attempt+1))
    list(ThreadPoolExecutor(6).map(download,manifest['files']))
    (root/'source-manifest.json').write_text(json.dumps(manifest,indent=2))
    print('Verified official ITU source:',manifest['commit'],flush=True)


if __name__=='__main__': install(sys.argv[1])
