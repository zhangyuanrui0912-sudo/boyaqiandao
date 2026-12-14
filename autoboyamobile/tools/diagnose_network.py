"""Public GET probes only: no stored sessions, credentials, or school mutations."""
import concurrent.futures
import json
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
from autoboya.webvpn import to_webvpn_url


def probe(url):
    started = time.monotonic()
    try:
        with httpx.Client(timeout=httpx.Timeout(12, connect=6), follow_redirects=False) as client:
            response = client.get(url)
            return dict(url=url, status=response.status_code,
                        seconds=round(time.monotonic()-started, 3),
                        server=response.headers.get('server'),
                        redirect=response.headers.get('location', '').split('?')[0],
                        bytes=len(response.content))
    except Exception as exc:
        return dict(url=url, error=type(exc).__name__, detail=str(exc),
                    seconds=round(time.monotonic()-started, 3))


if __name__ == '__main__':
    urls = ['https://d.buaa.edu.cn/', 'https://bykc.buaa.edu.cn/',
            to_webvpn_url('https://bykc.buaa.edu.cn/'),
            to_webvpn_url('https://sso.buaa.edu.cn/login')]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(probe, urls))
    output = ROOT / 'verification/0.1.6/public-network-probes.json'
    output.write_text(json.dumps(dict(checked_at=time.strftime('%Y-%m-%d %H:%M:%S %z'),
                                     results=results), ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(results, ensure_ascii=True, indent=2))
