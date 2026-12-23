---
name: xlsx
description: 读本地 Excel 目录连接器里的表：@ 到的对象就是某个 xlsx/csv 里的一张工作表，按这里的办法把整张表读干净。
---

# 读本地 Excel

连接器把一个文件夹（或单个文件）里的 `.xlsx` / `.xlsm` / `.csv` 接成了对象。
一个对象 = 一张工作表，引用长这样：

```
@xlsx:s:周报.xlsx::日报      ← @ 菜单点出来的标准形式
@xlsx:周报.xlsx:日报         ← 手写短形式，一样能认
```

连接器**只读**：它只打开文件读单元格，从不写回。要改表，得人自己在 Excel 里改，
或者你在本机用别的办法写（写完记得让人复核）。

## 表在哪

连接器的「地址」可以是**一个目录**，也可以是**单个文件**，两种读到的范围不一样：

- 填目录：目录里（含子目录，最多三层）所有 `.xlsx` / `.xlsm` / `.csv` 的工作表都能选。
- 填单个文件：只有这个文件的工作表能选，别处一个都看不到。

引用里的「文件名」是**相对连接器地址**的路径（子目录会带上前缀，如 `2026/周报.xlsx`）。
拿不到地址时按下面的顺序找：

1. 会话里 `@` 到的对象，正文里已经给了绝对路径（第一行「只给前 20 行。要看全表就直接
   读这个文件：…」），照抄那个路径。
2. 需要自己找时，先问人连接器的「地址」填的是哪个目录（或哪个文件），再按它去找。

## 把整张表读出来

本机不装 openpyxl / pandas 也能读——xlsx 就是个 zip 加几段 XML。要全表就用这段：

```bash
python - <<'PY'
import re, sys, zipfile
from xml.etree import ElementTree as ET

path, sheet = r"C:\path\to\周报.xlsx", "日报"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
with zipfile.ZipFile(path) as z:
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        shared = ["".join(t.text or "" for t in si.iter(NS + "t"))
                  for si in root.findall(NS + "si")]
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    names = [s.get("name") for s in wb.iter(NS + "sheet")]
    idx = names.index(sheet) + 1                      # 表顺序 = sheetN.xml 的序号
    xml = z.read(f"xl/worksheets/sheet{idx}.xml")
for row in ET.fromstring(xml).iter(NS + "row"):
    cells = []
    for c in row.findall(NS + "c"):
        v = c.find(NS + "v")
        t = (c.text or "") if v is None else (v.text or "")
        cells.append(shared[int(t)] if c.get("t") == "s" and t.isdigit() else t)
    print(cells)
PY
```

CSV 更省事：`python -c "import csv,sys;[print(r) for r in csv.reader(open(sys.argv[1],encoding='utf-8-sig'))]" 文件.csv`

## 读的时候注意

- **日期可能还是数字**：连接器正文里已经把日期格式的单元格转成 `2026-12-22` 了；
  自己读原始 XML 时，`45678` 这种多半是日期（起算 1899-12-30），别当成普通数字报出去。
- **合并单元格**只有左上角那个格子有值，其余是空的。按表算数时先跟人确认合并范围。
- **空行空列**连接器已经裁掉了尾部的，中间的空行还在，按行号对账时要留着。
- **同名文件**在子目录里会带路径前缀区分，引用时别把前缀丢了。
- 表里可能有公式：读到的 `t="str"` 是公式结果（值是对的），`<f>` 才是公式本身。

## 引用之前先确认

`@` 菜单里选中一张表，会话里只拿到它的「文件名 / sheet 名 + 行列数」，**正文不会自动
进上下文**。要真看内容，按上面把表读出来再回答；不要凭表名猜里面有什么。

工作簿里有多张表时，先看全都有哪几张（`@xlsx:s:` 后面不写内容会列出目录里所有表），
再决定读哪一张，别只读默认的第一张。
