"""生成 custom_components/echorosetta/pinyin.py 的拼音表。

为什么要把表打进仓库、而不是 import pypinyin：
  · 集成一直 requirements: []，加依赖会让 HA 启动时去 PyPI 装包，
    离线或装包失败就直接加载不了 —— 为了一个「同音字比较」不值得。
  · 表只收 GB2312 的 6763 个汉字（一级+二级），指令和设备名里的字几乎都在，
    文件约 12 KB，import 时解析成一个 dict，开销可以忽略。

跑法：python -m pip install pypinyin && python scripts/gen_pinyin.py
"""

import pathlib
import re

from pypinyin import Style, pinyin

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "custom_components" / "echorosetta" / "pinyin.py"

HEAD = '''"""常用汉字 → 拼音（无声调）。**由 scripts/gen_pinyin.py 生成，别手改。**

只收 GB2312 的 6763 个汉字：设备名、口令里的字基本都在里面，表外的字
退回按字形比较。多音字把每个读音都记上 —— 判同音时「任一读音相同」即算，
「行」在「银行」和「行走」里都对得上。
"""

_PY_DATA = """\\
'''

TAIL = '''"""

# 字 → [拼音, ...]；多音字有多个
PINYIN = {}
for _line in _PY_DATA.splitlines():
    _parts = _line.split(" ")
    if len(_parts) < 2:
        continue
    _syl, _chars = _parts[0], _parts[1]
    for _ch in _chars:
        PINYIN.setdefault(_ch, []).append(_syl)
del _line, _parts, _syl, _chars, _ch
'''


def main():
    groups = {}
    kept = 0
    for cp in range(0x4E00, 0x9FFF + 1):
        ch = chr(cp)
        try:
            ch.encode("gb2312")
        except UnicodeEncodeError:
            continue
        readings = [r for r in (pinyin(ch, heteronym=True, style=Style.NORMAL) or [[]])[0]
                    if re.fullmatch(r"[a-z]+", r or "")]
        if not readings:
            continue
        kept += 1
        for r in set(readings):
            groups.setdefault(r, []).append(ch)

    lines = [syl + " " + "".join(chars) for syl, chars in sorted(groups.items())]
    body = "\n".join(lines) + "\n"
    OUT.write_text(HEAD + body + TAIL, encoding="utf-8")
    print("汉字 %d 个，音节 %d 个，文件 %.1f KB"
          % (kept, len(groups), OUT.stat().st_size / 1024))


if __name__ == "__main__":
    main()
