---
name: impact-py
description: 纯 Python 仓（Flask + 模板）改动的 import 级影响面：改了这些文件，仓内还有谁会被带着一起验。用 `python skills/impact-py/scan.py <文件...>` 出一条结论行，或 `--json` 拿明细。
---

# impact-py

## 什么时候用

- 合并前想知道「我改了 `autoloop/factory/history.py`，除了自己还有谁受影响」；
- 事故时想知道「这条链上谁引用了出问题的模块」（配 `factory/factory` 的时间轴一起看）；
- **不要**用它做跨仓分析、符号级调用图、类型推断——它只认本仓内的 import 边。

## 为什么有这个，而不是直接用 `code-impact-analysis`

公共 skill（`.user_skills/code-impact-analysis`）面向 C/C++/Java/GaussDB/表式 MQ：
规则按 `#include`、`import com.x`、SQL 读表写表来配。在纯 Python 仓上实测失效：

- `from pathlib import Path` 被当成「从表 pathlib 读数据」；
- `tech_of_ext()` 没有 `.py` 分支，技术栈落 `other`，符号、引用、覆盖率全为 0。

那个 skill 跨项目共用、自带 68 项自测，改它无法验证别处没坏。所以这里不做「改造它」，
而是在本仓内单起一个只做 import 级的版本——两套并存，口径各自写清。

## 怎么用

```bash
# 一条结论行 + 明细
python skills/impact-py/scan.py autoloop/factory/history.py
# 只拿数据
python skills/impact-py/scan.py autoloop/factory/service.py autoloop/templates/factory.html --json
```

输出形如：

```
改了 1 个模块，仓内 4 个文件 import 了它们（4 处）：autoloop/factory/__init__.py:7、autoloop/factory/assistant.py:24 …
```

改的是模板时不会算 import，只报 `render_template` / `{% include %}` 引用。

## 口径与边界（先说清，免得当能力用错）

| 做 | 不做 |
|---|---|
| 同仓 `.py` 的 `import` / `from … import`，含相对 import | 跨仓、跨 npm 包的依赖 |
| `templates/*.html` 的 `render_template('x.html')` 与 `{% include %}` | 符号级「调用了哪个函数」 |
| 包（`__init__.py`）改动时把引用子树模块的文件算进来 | `importlib` 动态导入 |
| 只读源码，不落盘 | 类型推断、别名追踪 |

## 在 AutoLoop 里怎么被用

- 服务端：`autoloop/factory/impact.py` 是唯一实现，`service.ticket_timeline()` 把它的
  一行结论拼在时间轴文本最前面——门禁「会影响谁」那一行就是这个。
- 反查边只扫一次，进程内留 90 秒（`AUTOLOOP_IMPACT_TTL` 可调）；改完代码想立刻看到
  新边就调 `impact.clear_cache()`，不用重启。
- 冷启约 1.7 秒（读 350 个 py 文件），命中缓存约 3 毫秒。
