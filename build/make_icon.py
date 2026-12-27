"""MTG Arena AI Coach cok boyutlu Windows uygulama ikonu ureticisi."""
from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent / "icon.ico"
SIZE = 256

img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)

# Koyu yuvarlatilmis arka plan
draw.rounded_rectangle([12, 12, SIZE - 12, SIZE - 12], radius=56, fill=(14, 20, 29, 255), outline=(217, 169, 75, 255), width=10)

# Ic cerceve pariltisi
draw.rounded_rectangle([32, 32, SIZE - 32, SIZE - 32], radius=40, outline=(139, 92, 246, 170), width=4)

# Merkezde 4 koseli altin yildiz (✦)
cx, cy = SIZE // 2, SIZE // 2
outer_r = 76
inner_r = 22
pts = [
    (cx, cy - outer_r),
    (cx + inner_r, cy - inner_r),
    (cx + outer_r, cy),
    (cx + inner_r, cy + inner_r),
    (cx, cy + outer_r),
    (cx - inner_r, cy + inner_r),
    (cx - outer_r, cy),
    (cx - inner_r, cy - inner_r),
]
draw.polygon(pts, fill=(217, 169, 75, 255))
draw.ellipse([cx - 12, cy - 12, cx + 12, cy + 12], fill=(248, 243, 212, 255))

OUT.parent.mkdir(parents=True, exist_ok=True)
img.save(OUT, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print(f"Created icon: {OUT}")
