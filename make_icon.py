# -*- coding: utf-8 -*-
"""生成多尺寸 icon.ico（两台显示器 + 跨屏鼠标指针）。"""
from PIL import Image, ImageDraw

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

BG = (15, 23, 42, 255)       # slate-900
EDGE = (56, 189, 248, 255)   # sky-400
SCR = (30, 41, 59, 255)      # slate-800
WHITE = (248, 250, 252, 255)

# 圆角背景
d.rounded_rectangle([16, 16, S - 16, S - 16], radius=200, fill=BG)

# 左显示器
d.rounded_rectangle([92, 300, 470, 650], radius=26, outline=EDGE, width=26, fill=SCR)
# 右显示器（半透明感：稍暗边框）
d.rounded_rectangle([554, 300, 932, 650], radius=26, outline=(125, 211, 252, 255), width=26, fill=SCR)
# 支架
d.rectangle([246, 650, 316, 740], fill=EDGE)
d.rounded_rectangle([190, 738, 372, 776], radius=10, fill=EDGE)
d.rectangle([708, 650, 778, 740], fill=(125, 211, 252, 255))
d.rounded_rectangle([652, 738, 834, 776], radius=10, fill=(125, 211, 252, 255))

# 跨屏连接箭头（示意鼠标穿梭）
d.line([400, 475, 624, 475], fill=(56, 189, 248, 255), width=18)
d.polygon([(624, 445), (672, 475), (624, 505)], fill=(56, 189, 248, 255))
d.polygon([(400, 445), (352, 475), (400, 505)], fill=(56, 189, 248, 255))

# 白色鼠标指针（在右侧屏幕内）
pts = [(690, 410), (690, 640), (742, 578), (778, 668), (826, 648), (790, 560), (872, 560)]
d.polygon(pts, fill=WHITE, outline=(15, 23, 42, 255), width=12)

img = img.resize((256, 256), Image.LANCZOS)
img.save("icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("icon.ico 已生成")
