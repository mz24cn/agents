#!/usr/bin/env python3
r"""
前端 API 路径契约守卫（审计 §4.6 FE-05 / §10 P1-13）。

前端 `web/src/lib/api.js` 是全仓唯一的 /v1 声明层（46 个导出对象、83 个调用点）。
它一旦写了后端没有的路径，浏览器里就表现为「按钮按了转圈、控制台一条 404」，
而后端测试全绿 —— 已有的 tests/test_route_table_guard.py 只看路由表自身是否完整，
两边都没人对着对面检查。这个测试把两头接上：

1. api.js 里每个 `request('VERB', '/v1/...')` 调用点都必须在 runtime.handler_base._ROUTES
   里命中**同一个方法**的路由（不只是「有个同路径的别的方法」）；
2. 路由 pattern 里的转换器段（通配段与数字段）用数字样本去匹配，
   所以 `(\d+)` 这种严格要求也真的会被检查到；
3. 审计点名过的「前端调不存在的接口」必须保持不再出现，防止哪天又加回来。

真实表（_ROUTES）是唯一权威，这里不维护前端路径快照，因此后端加路由不会让这个测试烂掉；
只有前端「调到没有的路径」才会红。

不覆盖的范围（有意）：
  * SSE 的 `/v1/infer`（前端走 fetch stream，不在 request() 里）；
  * 组件里手写的 apiFetch 字面量（例如 setup 重启轮询 /v1/setup?op=hello）；
    这些走的是同一张表，但要抽 AST 才能可靠拿到，P2 再收。
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:          # 直接 python3 tests/xxx.py 运行时也能 import runtime
    sys.path.insert(0, ROOT)

import runtime.handler_base as handler_base
API_JS = os.path.join(ROOT, 'web', 'src', 'lib', 'api.js')

# request('GET', '/v1/...') / request('POST', `/v1/...${x}`) —— 只认字面量以 /v1 开头的
_CALL_RE = re.compile(
    r"""request\(\s*'(GET|POST|PUT|DELETE)'\s*,\s*(['\"`])(/v1/[^'\"`\n]*)\2"""
)

# 审计 §4.6 FE-05 的现存漂移样本：后端没有这些路由，前端也不许再调
_BANNED_PATHS = (
    '/v1/workspace/tree',                # 后端只有 list/children/search（懒加载走 children）
    '/v1/sessions/batch-delete',         # 无路由：批量删除从来不在协议里
    '/v1/sessions/revoke-before',        # 无路由：撤销是 /v1/sessions/<sid>/revoke
    '/v1/sessions/tree/terminal-layer',  # 真实路由是 .../terminal/layer[/update|/remove]
)


def _load_routes():
    return {method: [(p.pattern, handler) for p, handler, _conv in rows]
            for method, rows in handler_base._ROUTES.items()}


def _read_api_js():
    with open(API_JS, 'r', encoding='utf-8') as f:
        return f.read()


def _call_sites():
    """api.js 里的 request() 调用点 → [(verb, raw_path, probe_path)]。

    插值段用 '42' 替换：既满足通配段 ([^/]+)，也满足路由里 d+ 这类数字约束。
    查询串剥掉（路由 pattern 不匹配 ? 之后的部分）。
    """
    sites = []
    for verb, _quote, raw in _CALL_RE.findall(_read_api_js()):
        clean = raw.split('?')[0].rstrip('/')
        probe = re.sub(r"\$\{[^}]*\}", '42', clean)
        sites.append((verb, raw, probe))
    return sites


def test_route_table_is_available():
    routes = _load_routes()
    assert routes, 'runtime.handler_base._ROUTES 为空 —— 路由表结构变了，先修这个守卫'
    assert set(routes) >= {'GET', 'POST'}, f'路由表方法不全: {sorted(routes)}'


def test_api_js_has_enough_call_sites_to_trust_the_scan():
    """抽取式子本身要没烂：调用点数量掉了到阈值以下，说明 api.js 结构变了、
    这个守卫已经不再真正检查任何东西。阈值取当前 83 的 70%（约 58），
    留出正常重构余量，但足以发现正则失效导致的「静默全过」。"""
    sites = _call_sites()
    assert len(sites) >= 58, (
        f'web/src/lib/api.js 只解析出 {len(sites)} 个 request() 调用点（历史基线 83）；'
        '抽取式已不可信，请同步修 tests/test_frontend_api_paths.py 的 _CALL_RE'
    )


def test_every_frontend_path_is_routed_with_the_same_method():
    routes = _load_routes()
    missing = []
    for verb, raw, probe in _call_sites():
        rows = routes.get(verb, [])
        if any(re.match(pattern, probe) for pattern, _handler in rows):
            continue
        # 同路径在别的动词下有路由 → 单独报出来：这类「方法写错」在浏览器里同样是 404/405，
        # 但排查方向完全不同（前端动词 vs 后端缺路由）。
        other = [m for m, mrows in routes.items()
                 if m != verb and any(re.match(p, probe) for p, _h in mrows)]
        if other:
            missing.append(f'{verb} {raw} —— 路径存在但方法不对，后端只有 {sorted(other)}')
        else:
            missing.append(f'{verb} {raw} —— 后端没有任何方法匹配 {probe}')
    assert not missing, '前端调用了后端不存在的路径:\n  ' + '\n  '.join(sorted(missing))


def test_banned_dead_paths_stay_dead():
    src = _read_api_js()
    # 只查调用点，注释里提到这些路径（例如解释「后端没有这条路由」）是允许的
    called = {raw.split('?')[0] for _v, raw, _p in _call_sites()}
    hit = sorted(p for p in _BANNED_PATHS if p in called)
    assert not hit, f'这些接口后端不存在，却又被前端调用了: {hit}'


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print(f'PASS {name}')
