#!/usr/bin/env python3
"""歌譜資料加解密工具。需要環境變數 MUSESCORE_KEY（主金鑰，base64）。

  python3 tools/songtool.py list                 列出目錄
  python3 tools/songtool.py get <id> [檔案.json]  解密一首歌的資料
  python3 tools/songtool.py put <檔案.json> [--title 歌名 --ts 筆畫 --artist 歌手 --as 筆畫]
                                                 加密寫入 s/<id>.bin；給了目錄欄位就同時新增／更新目錄
  python3 tools/songtool.py remove <id>           從目錄移除（並刪除 s/<id>.bin）
"""
import os, sys, json, base64, argparse
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AD = b'musescore'
def key():
    k = os.environ.get('MUSESCORE_KEY')
    if not k: sys.exit('請先設定環境變數 MUSESCORE_KEY（主金鑰）')
    return AESGCM(base64.b64decode(k))
def dec(path): b = open(path, 'rb').read(); return key().decrypt(b[:12], b[12:], AD)
def enc(path, data): iv = os.urandom(12); open(path, 'wb').write(iv + key().encrypt(iv, data, AD))
def catalog(): return json.loads(dec(os.path.join(ROOT, 'catalog.bin')))
def save_catalog(c): enc(os.path.join(ROOT, 'catalog.bin'), json.dumps(c, ensure_ascii=False).encode())
p = argparse.ArgumentParser(); sub = p.add_subparsers(dest='cmd', required=True)
sub.add_parser('list')
g = sub.add_parser('get'); g.add_argument('id'); g.add_argument('out', nargs='?')
u = sub.add_parser('put'); u.add_argument('file'); u.add_argument('--title'); u.add_argument('--ts', type=int); u.add_argument('--artist'); u.add_argument('--as', dest='as_', type=int)
r = sub.add_parser('remove'); r.add_argument('id')
a = p.parse_args()
if a.cmd == 'list':
    for c in catalog(): print(f"{c['id']:32} {c['title']}（{c['ts']} 畫）  {c['artist']}（{c['as']} 畫）")
elif a.cmd == 'get':
    S = json.loads(dec(os.path.join(ROOT, 's', a.id + '.bin')))
    t = json.dumps(S, ensure_ascii=False, indent=1)
    open(a.out, 'w').write(t) if a.out else print(t)
elif a.cmd == 'put':
    S = json.load(open(a.file)); sid = S['id']
    assert sid.replace('-', '').replace('_', '').isalnum(), 'id 只能用英數字、- 與 _'
    enc(os.path.join(ROOT, 's', sid + '.bin'), json.dumps(S, ensure_ascii=False).encode())
    if a.title:
        c = [x for x in catalog() if x['id'] != sid]
        c.append({'id': sid, 'title': a.title, 'ts': a.ts, 'artist': a.artist, 'as': a.as_}); save_catalog(c)
    print('已寫入', sid)
elif a.cmd == 'remove':
    save_catalog([x for x in catalog() if x['id'] != a.id])
    f = os.path.join(ROOT, 's', a.id + '.bin')
    if os.path.exists(f): os.remove(f)
    print('已移除', a.id)
