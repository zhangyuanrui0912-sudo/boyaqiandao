from pathlib import Path
import hashlib
import urllib.request
import zipfile

ROOT=Path(__file__).resolve().parents[1]
TOOLS=ROOT/'tools'
ZIP=TOOLS/'downloads/gradle-8.11.1-bin.zip'
URL='https://downloads.gradle.org/distributions/gradle-8.11.1-bin.zip'
TOOLS.mkdir(parents=True,exist_ok=True)
ZIP.parent.mkdir(parents=True,exist_ok=True)
with urllib.request.urlopen(URL+'.sha256',timeout=60) as response:
    expected=response.read().decode().strip()
if not ZIP.exists():
    print('Downloading Gradle 8.11.1',flush=True)
    with urllib.request.urlopen(URL,timeout=90) as response, ZIP.open('wb') as output:
        while block:=response.read(1024*1024): output.write(block)
if hashlib.sha256(ZIP.read_bytes()).hexdigest()!=expected: raise RuntimeError('Gradle SHA256 mismatch')
with zipfile.ZipFile(ZIP) as archive:
    for entry in archive.infolist():
        dest=(TOOLS/entry.filename).resolve()
        if not dest.is_relative_to(TOOLS.resolve()): raise RuntimeError('Unsafe ZIP entry')
    archive.extractall(TOOLS)
print('Gradle verified and extracted.',flush=True)
