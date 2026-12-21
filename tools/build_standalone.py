#!/usr/bin/env python3
"""把 song.html 四譜播放器（內嵌 abcjs）打包進 standalone_template.html，產生單一檔案的獨立抓譜工具。"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(ROOT), '自動抓譜工具（獨立版）.html')

song = open(os.path.join(ROOT, 'song.html'), encoding='utf-8').read()
lib = open(os.path.join(ROOT, 'lib', 'abcjs.js'), encoding='utf-8').read()
tag = '<script src="lib/abcjs.js"></script>'
assert tag in song, 'song.html 找不到 abcjs 引用'
player = song.replace(tag, '<script>' + lib + '</script>', 1)

js = json.dumps(player, ensure_ascii=False).replace('</', '<\\/').replace('<!--', '<\\!--')
tpl = open(os.path.join(ROOT, 'tools', 'standalone_template.html'), encoding='utf-8').read()
assert tpl.count('__PLAYER_JSON__') == 1
out = tpl.replace('__PLAYER_JSON__', js)
open(OUT, 'w', encoding='utf-8').write(out)
print(f'已產生：{OUT}（{len(out.encode("utf-8")) // 1024} KB）')
