"""Copy source only; never accounts, passwords, caches, or desktop environment."""
from pathlib import Path
import hashlib
import json
import shutil

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parent / 'AutoBoya'
DEST = ROOT / 'app/src/main/python/autoboya'
DEST.mkdir(parents=True, exist_ok=True)
manifest = {}
for source in sorted((SOURCE / 'autoboya').glob('*.py')):
    target = DEST / source.name
    shutil.copyfile(source, target)
    manifest[source.name] = hashlib.sha256(source.read_bytes()).hexdigest()
shutil.copyfile(SOURCE / 'LICENSE', ROOT / 'UPSTREAM-LICENSE')
tests = ROOT / 'tests/upstream'
tests.mkdir(parents=True, exist_ok=True)
for source in sorted((SOURCE / 'tests').glob('*.py')):
    shutil.copyfile(source, tests / source.name)
(ROOT / 'core-provenance.json').write_text(
    json.dumps({
        'source': str(SOURCE),
        'version': '0.1.5',
        'bundled_in': 'AutoBoyaMobile 0.1.8',
        'authentication_reference': {
            'repository': 'https://github.com/BUAASubnet/UBAA',
            'branch': 'main',
            'revision': '28b106408b6b42c6e22d0de64d0cc502e0539faf',
        },
        'sha256': manifest,
    }, indent=2) + '\n',
    encoding='utf-8',
)
print('Copied', len(manifest), 'unchanged source files; no desktop data copied.')
