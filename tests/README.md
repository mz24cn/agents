# 测试目录布局

`tests/` 按**被测层**分桶，不按功能主题分主题。目的是让"改哪层 → 跑哪桶"这件事不用回忆。

| 目录 | 守的是什么 | 在默认 lane 里 |
|---|---|---|
| `runtime/` | `runtime/` 包内行为：推理循环、上下文压缩、会话/树/标签、路由 handler、工作区、隧道 | ✅ |
| `tui/` | `tui/` 终端 UI：渲染、终端、入口、客户端工具 | ✅ |
| `contract/` | 跨层契约，两边都会烂：`web/src/lib/api.js` ↔ 后端路由表、路由表自身、三套 AskUser 实现、完成提示音资源 | ✅ |
| `release/` | 打包产物与依赖：安装包内容、静态资源升级、`requirements` 与实际 import | ✅ |
| `repo/` | 仓库级静态守卫：py37 兼容、注解守卫、懒加载爆炸半径、本布局自身 | ✅ |
| `examples/` | `examples/` 下的示例客户端（它们会直接 import `runtime`） | ✅ |
| `accessories/` | `accessories/` 侧：ASR、OCR MCP、online debugger、adb 验证码读取 | ❌ |

## 默认 lane

`pytest.ini` 的 `testpaths` 列出上面除 `accessories/` 之外的桶，所以：

```bash
python -m pytest                      # 默认 lane，全部在本环境内可跑
python -m pytest tests/runtime -q     # 改 runtime 时
python -m pytest tests/contract -q    # 改路由/web 调用点时
```

`accessories/` 不在默认 lane 里，因为**它测的代码不在本环境运行**——ASR 服务跑在另一台机器上，
`runtime/handler_asr.py` 只是一条到 `127.0.0.1:7996` 的 HTTP 桥。显式指定路径即可运行：

```bash
python -m pytest tests/accessories -q
```

`tests/accessories/conftest.py` 里有一道 torch 探针：**子进程**里 `import torch`。原生库坏掉时
`import torch` 不是抛异常，而是把解释器一起 Abort（exit 134），`pytest.importorskip` 拦不住——
所以探针失败时直接不收集那 6 个 ASR 引擎文件，并在 header 里说明原因。

## 三条隐式约定

`tests/repo/test_suite_layout.py` 会强制它们，破坏时是静默的，所以必须写成测试：

1. `tests/` 顶层不放 `test_*.py`。
2. 每个桶都有 `__init__.py`，`tests/__init__.py` 也在：`from tests.runtime.test_x import ...`
   这类跨文件复用靠它，pytest 默认 import 模式下仓库根进 `sys.path` 也靠它。
3. 测试文件**恰好位于仓库根下两级**。约 30 个文件用 `Path(__file__).parents[2]`（或三层
   `os.path.dirname`）反推仓库根去读源码文件；再套一层，这些守卫会读到一个不存在的目录、
   拿到空集合、然后漂亮地通过。

新增桶时记得同步 `pytest.ini` 的 `testpaths`（或把它加进 `test_suite_layout.py` 的
`DEFAULT_LANE_EXCLUDED` 并写清理由），否则那个桶永远不会被跑到。
