"""Erzeugt das Programmsymbol: python3 assets/make_icon.py assets  (braucht Pillow)"""
from PIL import Image, ImageDraw
import math, sys
out = sys.argv[1]
S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
# Hintergrund: abgerundetes Quadrat mit vertikalem Verlauf (macOS-Raster: 824px Fläche, 100px Rand)
m, r = 100, 185
grad = Image.new("RGBA", (S, S))
gd = ImageDraw.Draw(grad)
top, bot = (37, 122, 235), (12, 74, 170)
for y in range(S):
    t = y / S
    gd.line([(0, y), (S, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bot)) + (255,))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([m, m, S - m, S - m], r, fill=255)
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)
W = (255, 255, 255, 255)
# Ordner
fx0, fx1, fy0, fy1 = 245, 779, 378, 728
d.rounded_rectangle([fx0, fy0 - 52, fx0 + 210, fy0 + 30], 28, fill=(255, 255, 255, 215))
d.rounded_rectangle([fx0, fy0, fx1, fy1], 36, fill=W)
# Pfeil nach unten in den Ordner
c = (S // 2)
blue = (20, 92, 200, 255)
d.rectangle([c - 38, 432, c + 38, 572], fill=blue)
d.polygon([(c - 115, 560), (c + 115, 560), (c, 672)], fill=blue)
# Pfeil von oben (Wolke/Download angedeutet) – kleiner Bogen über dem Ordner
img.resize((256, 256), Image.LANCZOS).save(out + "/icon-256.png")
img.save(out + "/icon.icns", sizes=[(16,16),(32,32),(64,64),(128,128),(256,256),(512,512),(1024,1024)])
img.save(out + "/icon.ico", sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
