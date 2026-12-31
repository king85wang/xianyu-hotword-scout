import json
from pathlib import Path
from fetcher import HttpFetcher, CaptchaError

f = HttpFetcher(Path('runtime/cookies.txt'))
last = {}
orig = f._mtop_request

def spy(api, url, data, spm):
    resp, err = orig(api, url, data, spm)
    last['raw'] = resp.text
    return resp, err

f._mtop_request = spy
try:
    f.search('连衣裙', 1)
    print('search OK (no captcha?)')
except CaptchaError as e:
    print('captcha hit:', str(e)[:60])

raw = last.get('raw', '')
print('raw len:', len(raw))
try:
    j = json.loads(raw)
    print('ret:', j.get('ret'))
    d = j.get('data') or {}
    if isinstance(d, dict):
        print('data keys:', list(d.keys())[:15])
        for k in ('redirect', 'url', 'href', 'punishUrl'):
            if d.get(k):
                print(k, '= <redacted, len', len(str(d[k])), '>')  # punishUrl 可能带令牌参数，不落日志
except Exception as ex:
    print('parse fail:', ex)
    print('<raw redacted>')  # 原始响应可能含令牌/会话信息，不打印
