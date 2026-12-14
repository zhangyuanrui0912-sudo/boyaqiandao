"""Download verified official Android build tools into this project only."""
from pathlib import Path
import hashlib
import json
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / 'tools' / 'android-sdk'
DOWNLOADS = ROOT / 'tools' / 'downloads'
BASE = 'https://dl.google.com/android/repository/'

def download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=90) as response, dest.open('wb') as output:
        while block := response.read(1024 * 1024):
            output.write(block)

def local(node, name):
    return next((x for x in node if x.tag.rsplit('}', 1)[-1] == name), None)

def install(repo, package_id, target):
    package = next(x for x in repo.iter() if x.tag.rsplit('}', 1)[-1] == 'remotePackage' and x.get('path') == package_id)
    archives = local(package, 'archives')
    archive = next(x for x in archives if local(x, 'host-os') is None or local(x, 'host-os').text == 'windows')
    complete = local(archive, 'complete')
    relative = local(complete, 'url').text
    checksum = local(complete, 'checksum')
    path = DOWNLOADS / relative.rsplit('/', 1)[-1]
    print('Downloading', package_id, relative, flush=True)
    if not path.exists():
        download(BASE + relative, path)
    digest = hashlib.new(checksum.get('type', 'sha1'), path.read_bytes()).hexdigest()
    if digest != checksum.text.strip():
        raise RuntimeError('Official archive checksum mismatch: ' + str(path))
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as archive_file:
        infos = archive_file.infolist()
        # Official platform/build-tools archives have a single top-level directory.
        for info in infos:
            parts = Path(info.filename).parts[1:]
            if not parts:
                continue
            dest = target.joinpath(*parts).resolve()
            if not dest.is_relative_to(target.resolve()):
                raise RuntimeError('Unsafe archive entry')
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive_file.open(info) as source, dest.open('wb') as output:
                    while block := source.read(1024 * 1024):
                        output.write(block)
    print('Installed', target, flush=True)
    return {'package': package_id, 'url': BASE + relative, 'checksum': digest}

def main():
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    repo_path = DOWNLOADS / 'repository.xml'
    download(BASE + 'repository2-3.xml', repo_path)
    repo = ET.parse(repo_path).getroot()
    results = []
    for package_id, target in [('platforms;android-36', SDK / 'platforms' / 'android-36'),
                               ('build-tools;36.0.0', SDK / 'build-tools' / '36.0.0')]:
        results.append(install(repo, package_id, target))
    (ROOT / 'tools' / 'download-provenance.json').write_text(json.dumps(results, indent=2), encoding='utf-8')

if __name__ == '__main__':
    main()
