---
name: check-python
description: 审查一个 Python 文件，按准确性、边界输入和可测试性列出发现
---

使用 read_file 阅读用户指定的文件，再用 load_skill 加载本目录的 checklist.md。
按清单逐项给出证据和文件行号。没有发现问题时写出已检查的边界和仍缺少的测试。
