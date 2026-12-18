#!/usr/bin/env python3
"""歌譜資料加解密與目錄發佈工具。

金鑰讀取順序：
  1. 環境變數 MUSESCORE_KEY（主金鑰，base64）
  2. 本機快取 ~/.config/musescore/master.key（由 `unlock` 指令透過網站密碼解鎖儲存）
  3. 環境變數 MUSESCORE_PASSWORD（自動解開 key.json）

指令範例：
  python3 tools/songtool.py unlock                          輸入網站密碼並儲存本機金鑰快取
  python3 tools/songtool.py list                            列出目錄
  python3 tools/songtool.py get <id> [檔案.json]             解密一首歌的資料
  python3 tools/songtool.py put <檔案.json> [--title 歌名 --artist 歌手 --push]
                                                            加密寫入 s/<id>.bin 並自動算筆畫更新目錄（加 --push 自動推上 GitHub）
  python3 tools/songtool.py remove <id> [--push]            從目錄移除（並刪除 s/<id>.bin）
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
import subprocess
import sys
import unicodedata
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AD = b'musescore'
KEY_CACHE_PATH = os.path.expanduser('~/.config/musescore/master.key')


def first_char_strokes(text: str) -> int:
    """自動計算字串第一個中文字的標準筆畫數（若為英數則回傳 1）。"""
    if not text:
        return 1
    text = text.strip()
    target = text[0]
    for ch in text:
        if '\u4e00' <= ch <= '\u9fff':
            target = ch
            break
    if '\u4e00' <= target <= '\u9fff':
        try:
            from strokes import strokes as get_strokes
            val = int(get_strokes(target))
            if val > 0:
                return val
        except Exception:
            pass
    if unicodedata.category(target).startswith(('L', 'N')):
        return 1
    return 1


def unwrap_key_with_password(password: str, key_json_path: str = None) -> bytes:
    """使用網站解鎖密碼解開 key.json 取得 32-byte 主金鑰（與 index.html WebCrypto 完全相同）。"""
    kp = key_json_path or os.path.join(ROOT, 'key.json')
    if not os.path.exists(kp):
        raise RuntimeError(f'找不到 {kp}')
    k = json.load(open(kp, encoding='utf-8'))
    salt = base64.b64decode(k['salt'])
    iv = base64.b64decode(k['iv'])
    ct = base64.b64decode(k['ct'])
    iters = int(k.get('iter', 600000))
    kek = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iters, dklen=32)
    return AESGCM(kek).decrypt(iv, ct, None)


def save_cached_key(raw_key: bytes):
    os.makedirs(os.path.dirname(KEY_CACHE_PATH), mode=0o700, exist_ok=True)
    b64 = base64.b64encode(raw_key).decode('ascii')
    with open(KEY_CACHE_PATH, 'w', encoding='utf-8') as f:
        f.write(b64 + '\n')
    os.chmod(KEY_CACHE_PATH, 0o600)


def load_raw_key(password: str = None) -> bytes:
    if password:
        raw = unwrap_key_with_password(password)
        save_cached_key(raw)
        return raw
    env_k = os.environ.get('MUSESCORE_KEY', '').strip()
    if env_k:
        return base64.b64decode(env_k)
    if os.path.exists(KEY_CACHE_PATH):
        cached = open(KEY_CACHE_PATH, encoding='utf-8').read().strip()
        if cached:
            return base64.b64decode(cached)
    env_pw = os.environ.get('MUSESCORE_PASSWORD', '').strip()
    if env_pw:
        raw = unwrap_key_with_password(env_pw)
        save_cached_key(raw)
        return raw
    sys.exit('尚未設定主金鑰！請先執行 `python3 tools/songtool.py unlock` 輸入網站密碼解鎖，或設定環境變數 MUSESCORE_KEY。')


def key(password: str = None) -> AESGCM:
    return AESGCM(load_raw_key(password))


def dec(path: str, aes: AESGCM = None) -> bytes:
    b = open(path, 'rb').read()
    return (aes or key()).decrypt(b[:12], b[12:], AD)


def enc(path: str, data: bytes, aes: AESGCM = None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    iv = os.urandom(12)
    open(path, 'wb').write(iv + (aes or key()).encrypt(iv, data, AD))


def catalog(aes: AESGCM = None) -> list:
    cpath = os.path.join(ROOT, 'catalog.bin')
    if not os.path.exists(cpath):
        return []
    return json.loads(dec(cpath, aes))


def save_catalog(c: list, aes: AESGCM = None):
    enc(os.path.join(ROOT, 'catalog.bin'), json.dumps(c, ensure_ascii=False).encode('utf-8'), aes)


def git_publish(paths: list, commit_msg: str) -> tuple[bool, str]:
    """將變更的加密歌譜與目錄 commit 並 push 到 GitHub origin main。"""
    try:
        rel_paths = [os.path.relpath(p, ROOT) for p in paths]
        subprocess.run(['git', '-C', ROOT, 'add', '--'] + rel_paths, check=True, capture_output=True, text=True)
        status = subprocess.run(['git', '-C', ROOT, 'status', '--porcelain', '--'] + rel_paths, check=True, capture_output=True, text=True)
        if not status.stdout.strip():
            return True, '檔案無變更，略過 commit'
        subprocess.run(['git', '-C', ROOT, 'commit', '-m', commit_msg], check=True, capture_output=True, text=True)
        push = subprocess.run(['git', '-C', ROOT, 'push', 'origin', 'main'], check=True, capture_output=True, text=True)
        return True, (push.stdout + '\n' + push.stderr).strip() or '已成功推送到 GitHub (origin/main)！'
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return False, f'Git 上傳失敗：{err}'


def upsert_song(song_dict: dict, title: str = None, artist: str = None, ts: int = None, as_: int = None, password: str = None, push: bool = False) -> dict:
    """供程式或 CLI 呼叫：加密寫入 s/<id>.bin、自動計算筆畫更新 catalog.bin，並可選自動推送 GitHub。"""
    aes = key(password)
    sid = song_dict['id']
    assert sid.replace('-', '').replace('_', '').isalnum(), 'id 只能用英數字、- 與 _'
    sbin = os.path.join(ROOT, 's', sid + '.bin')
    enc(sbin, json.dumps(song_dict, ensure_ascii=False).encode('utf-8'), aes)
    touched = [sbin]
    cat_entry = None
    if title:
        artist = (artist or '未知歌手').strip()
        ts_val = ts if ts is not None else first_char_strokes(title)
        as_val = as_ if as_ is not None else first_char_strokes(artist)
        c = [x for x in catalog(aes) if x['id'] != sid]
        cat_entry = {'id': sid, 'title': title, 'ts': ts_val, 'artist': artist, 'as': as_val}
        c.append(cat_entry)
        save_catalog(c, aes)
        touched.append(os.path.join(ROOT, 'catalog.bin'))
    push_ok, push_msg = True, ''
    if push:
        label = f"{title}（{artist}）" if title and artist else sid
        push_ok, push_msg = git_publish(touched, f"新增／更新歌譜：{label}")
    return {'id': sid, 'catalog_entry': cat_entry, 'pushed': push and push_ok, 'push_message': push_msg}


def main():
    p = argparse.ArgumentParser(description='歌譜加解密與目錄管理工具')
    sub = p.add_subparsers(dest='cmd', required=True)

    ul = sub.add_parser('unlock', help='輸入網站密碼解開 key.json 並儲存於本機快取')
    ul.add_argument('--password', help='網站解鎖密碼（未提供則互動式隱藏輸入）')

    sub.add_parser('list', help='列出目前目錄所有歌曲')

    g = sub.add_parser('get', help='解密單首歌曲 JSON')
    g.add_argument('id')
    g.add_argument('out', nargs='?')

    u = sub.add_parser('put', help='加密寫入歌曲並更新目錄')
    u.add_argument('file')
    u.add_argument('--title', help='目錄顯示歌名')
    u.add_argument('--ts', type=int, help='歌名首字筆畫（省略則自動計算）')
    u.add_argument('--artist', default='', help='歌手名稱')
    u.add_argument('--as', dest='as_', type=int, help='歌手首字筆畫（省略則自動計算）')
    u.add_argument('--push', action='store_true', help='自動 commit 並 push 到 GitHub')

    r = sub.add_parser('remove', help='從目錄移除歌曲並刪除 .bin')
    r.add_argument('id')
    r.add_argument('--push', action='store_true', help='自動 commit 並 push 到 GitHub')

    a = p.parse_args()
    if a.cmd == 'unlock':
        pw = a.password or getpass.getpass('請輸入簡譜網站解鎖密碼：')
        try:
            raw = unwrap_key_with_password(pw)
            aes = AESGCM(raw)
            cat = catalog(aes)
            save_cached_key(raw)
            print(f'解鎖成功！已驗證目錄（共 {len(cat)} 首歌），主金鑰已安全儲存至 {KEY_CACHE_PATH}')
        except Exception as e:
            sys.exit(f'密碼不正確或解鎖失敗：{e}')
    elif a.cmd == 'list':
        for c in catalog():
            print(f"{c['id']:32} {c['title']}（{c['ts']} 畫）  {c['artist']}（{c['as']} 畫）")
    elif a.cmd == 'get':
        S = json.loads(dec(os.path.join(ROOT, 's', a.id + '.bin')))
        t = json.dumps(S, ensure_ascii=False, indent=1)
        open(a.out, 'w', encoding='utf-8').write(t) if a.out else print(t)
    elif a.cmd == 'put':
        S = json.load(open(a.file, encoding='utf-8'))
        res = upsert_song(S, title=a.title, artist=a.artist, ts=a.ts, as_=a.as_, push=a.push)
        ce = res['catalog_entry']
        if ce:
            print(f"已寫入 {res['id']}：{ce['title']}（{ce['ts']} 畫）／{ce['artist']}（{ce['as']} 畫）")
        else:
            print('已寫入', res['id'])
        if a.push:
            print(res['push_message'])
            if not res['pushed']:
                sys.exit(1)
    elif a.cmd == 'remove':
        save_catalog([x for x in catalog() if x['id'] != a.id])
        f = os.path.join(ROOT, 's', a.id + '.bin')
        if os.path.exists(f):
            os.remove(f)
        print('已移除', a.id)
        if a.push:
            ok, msg = git_publish([os.path.join(ROOT, 'catalog.bin'), f], f"移除歌譜：{a.id}")
            print(msg)
            if not ok:
                sys.exit(1)


if __name__ == '__main__':
    main()
