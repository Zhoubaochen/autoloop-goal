import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
patterns = [
    "wechat_reading*.png", "wechat_reading*.jpg", "wechat_reading*.jpeg",
    "*阅读量*.png", "*阅读量*.jpg", "*阅读量*.jpeg",
    "*阅读*.png", "*阅读*.jpg", "*阅读*.jpeg",
]
files = []
for pattern in patterns:
    files.extend(root.glob(pattern))
files = sorted({p for p in files if p.is_file()})
if not files:
    print("FAIL: 未找到阅读量截图，请把截图放到目标目录并命名为 wechat_reading.png 或 阅读量截图.png")
    sys.exit(1)

shot = files[0]
if shot.stat().st_size <= 0:
    print(f"FAIL: 截图为空: {shot.name}")
    sys.exit(1)

try:
    from PIL import Image
    import pytesseract
except Exception as exc:
    print(f"FAIL: 已找到截图 {shot.name}，但缺少 OCR 依赖，无法判定阅读量: {exc}")
    print("请安装 Pillow、pytesseract 和中文语言包，或改为人工核验")
    sys.exit(1)

try:
    image = Image.open(shot)
    text = pytesseract.image_to_string(image, lang="chi_sim+eng")
except Exception as exc:
    print(f"FAIL: 截图 {shot.name} 无法识别: {exc}")
    sys.exit(1)

matches = re.findall(r"阅读(?:量|人数|个人)?\s*[:：]?\s*(\d{1,6})", text)
if not matches:
    print(f"FAIL: 截图 {shot.name} 中未识别到“阅读量 + 数字”")
    print("OCR 文本片段:", text[:200].replace("\n", " "))
    sys.exit(1)

value = max(int(n) for n in matches)
if value < 200:
    print(f"FAIL: 识别到阅读量 {value}，未达到 200")
    sys.exit(1)
print(f"PASS: 截图 {shot.name} 识别到阅读量 {value}，达到 200")
