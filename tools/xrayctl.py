#!/usr/bin/env python3
"""Small command-line client for xrayd. Token from $XRAYD_TOKEN or /etc/xrayd/config.toml."""
import json, os, sys, time, tomllib, urllib.request, urllib.error, asyncio
URL = os.environ.get('XRAYD_URL', 'http://127.0.0.1:8740/api/v1')
def token():
    if os.environ.get('XRAYD_TOKEN'): return os.environ['XRAYD_TOKEN']
    return tomllib.load(open('/etc/xrayd/config.toml', 'rb'))['server']['token']
def call(method, path, body=None, tok=None, raw=False):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Authorization': f'Bearer {tok or token()}', 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(); return r.status, (data if raw else json.loads(data))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')
async def watch(seconds, until=None):
    import websockets
    async with websockets.connect(URL.replace('http', 'ws') + '/events') as ws:
        await ws.send(json.dumps({'token': token()}))
        t_end = time.time() + seconds
        while time.time() < t_end:
            try: m = json.loads(await asyncio.wait_for(ws.recv(), t_end - time.time()))
            except asyncio.TimeoutError: break
            if m['type'] != 'hello': print('  event', {k: v for k, v in m.items() if k != 'time'})
            if until and m['type'] in until: return m
if __name__ == '__main__':
    cmd = sys.argv[1:]
    if cmd[0] == 'watch': asyncio.run(watch(float(cmd[1]), set(cmd[2:]) or None))
    else:
        s, d = call(cmd[0].upper(), cmd[1], json.loads(cmd[2]) if len(cmd) > 2 else None); print(s, json.dumps(d, indent=1))
