#!/usr/bin/env python3
r"""
完成提示音：web/public 里那两段铃声，以及「除了它们自己，没有别处需要保持一致」。

铃声是**前端静态资源**：Vite 把 web/public 原样拷进 web/dist，后端的静态服务
(`handler_base._handle_static_file`) 按文件路径直接发出，和 /logo.svg 一模一样。
所以这里**没有** /v1 接口 —— 有意没有：一条路径，一处声明，没有两边会漂移的余地。
代价是换一首铃必须重新构建前端，而不是往某个数据目录里丢一个文件。

这条选择要守的地方正好是它看不见失败的地方：

  1. 前端要的那个 URL，web/public 里真的有文件 —— 静态服务对不认识的路径会回
     index.html(200)，<audio> 解不开那段 HTML，于是「安静」，而不是控制台一条
     404。改名没改引用，在浏览器里就是这个形状；
  2. 文件真的是音频：容器头是浏览器认的 mp3（ID3v2 或 MPEG 帧头），不是占位符;
  3. 后端没有重新长出 /v1/sounds 路由 —— 同一个声音有两条路径，就是会烂的地方;
  4. web/dist 存在时（它是构建产物、不入库），里面也得有这两段：改了 src 忘了
     `npm run build` 是这里最常见的断法。
"""

import mimetypes
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:          # 直接 python3 tests/xxx.py 运行时也能 import runtime
    sys.path.insert(0, ROOT)

WEB_SRC = os.path.join(ROOT, 'web', 'src')
PUBLIC = os.path.join(ROOT, 'web', 'public')
DIST = os.path.join(ROOT, 'web', 'dist')

# 前端里出现过的铃声引用：静态路径，带扩展名（Vite 的 public 不参与 hash）。
_ASSET_RE = re.compile(r"""['"](/[A-Za-z0-9_-]+\.(?:mp3|ogg|wav|m4a))['"]""")


def _iter_js_files():
    for dirpath, dirnames, filenames in os.walk(WEB_SRC):
        dirnames[:] = [d for d in dirnames if d not in {'node_modules', '__pycache__'}]
        for filename in filenames:
            if filename.endswith('.js'):
                yield os.path.join(dirpath, filename)


def _referenced_clips():
    """(源文件, URL) pairs for every static audio the frontend names."""
    found = []
    for path in _iter_js_files():
        with open(path, 'r', encoding='utf-8') as f:
            for match in _ASSET_RE.finditer(f.read()):
                found.append((path, match.group(1)))
    return found


def test_frontend_names_clips_and_public_has_each_of_them():
    referenced = _referenced_clips()
    assert referenced, '前端里找不到任何铃声引用（lib/completion-sound.js 改名了？）'
    for source, url in referenced:
        target = os.path.join(PUBLIC, url.lstrip('/'))
        assert os.path.isfile(target), (
            f"{os.path.relpath(source, ROOT)} 要 {url}，但 {os.path.relpath(target, ROOT)} "
            "不存在 —— 补文件，或改引用"
        )
        # 断言的是「两边对齐」这件事，不是具体文件名：换成别的 clip 名也成立。
        assert url.startswith('/'), url
        assert mimetypes.guess_type(url)[0], f"{url} 的后端 MIME 猜不出来"


def test_the_two_expected_clips_are_real_mp3s():
    for name in ('success', 'failure'):
        path = os.path.join(PUBLIC, f'{name}.mp3')
        assert os.path.isfile(path), f"缺少 web/public/{name}.mp3"
        with open(path, 'rb') as f:
            head = f.read(10)
        # ID3v2（带标签的 mp3）或 MPEG 帧同步头。浏览器靠这个认容器，不靠扩展名。
        assert head[:3] == b'ID3' or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0), \
            f"web/public/{name}.mp3 的开头不是 mp3 容器：{head!r}"
        assert os.path.getsize(path) > 1000, f"web/public/{name}.mp3 小得不像一段声音"


def test_no_backend_endpoint_for_sounds():
    """铃声只有一条路径：静态文件。后端不许再长出一条 /v1/sounds。"""
    import runtime.handler_base as handler_base

    methods = ('GET', 'POST', 'PUT', 'DELETE') if hasattr(handler_base, '_ROUTES') else ()
    missing = [m for m in methods if m not in handler_base._ROUTES]
    assert not missing, f"_ROUTES 少了方法：{missing}（_ROUTES 的结构变了，这个守卫要看的地方也变了）"

    patterns = [pattern.pattern
                for method in methods
                for pattern, _handler, _conv in handler_base._ROUTES[method]]
    assert not [p for p in patterns if 'sound' in p.lower()], \
        f"/v1 里出现了声音路由：{[p for p in patterns if 'sound' in p.lower()]}"

    for module_name in ('handler_base', 'handler_api'):
        module = __import__(f'runtime.{module_name}', fromlist=['*'])
        assert not hasattr(module, '_handle_get_sound'), \
            f"runtime.{module_name} 又定义了 _handle_get_sound"


def test_built_frontend_carries_the_clips_when_it_exists():
    """web/dist 是构建产物（不入库）。它在，就得带上这两段。"""
    if not os.path.isdir(DIST):
        return                       # 没构建过的开发机：这条不适用，构建是开发流程的事
    for name in ('success', 'failure'):
        built = os.path.join(DIST, f'{name}.mp3')
        assert os.path.isfile(built), (
            f"web/dist/{name}.mp3 不在 —— web/public 改了没跑 npm run build，"
            "运行中的服务会安静地放 index.html 给 <audio>"
        )


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print(f'ok  {name}')
