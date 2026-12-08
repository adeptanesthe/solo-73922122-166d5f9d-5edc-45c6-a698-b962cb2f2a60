"""APNG 倒放服务。

纯 Python 标准库实现：
- :mod:`apng_reverse.codec`  APNG/PNG 分块解析、CRC 校验、流式解码与编码
- :mod:`apng_reverse.reverse` 正向合成完整帧并落盘，再按倒序编码
- :mod:`apng_reverse.server`  基于 stdlib ``http.server`` 的 HTTP API
- :mod:`apng_reverse.cli`     命令行入口
"""

__version__ = "1.0.0"
