"""Draw the app icon (three rising bars) and save it as .icns."""

import sys

from PIL import Image, ImageDraw

S = 2048  # drawn large, scaled down for smooth edges
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((200, 200, 1848, 1848), radius=370, fill=(17, 94, 64, 255))
for x, top, colour in (
    (520, 1150, (167, 224, 196, 255)),
    (884, 860, (214, 242, 227, 255)),
    (1248, 540, (255, 255, 255, 255)),
):
    d.rounded_rectangle((x, top, x + 280, 1500), radius=60, fill=colour)
img.resize((1024, 1024), Image.LANCZOS).save(sys.argv[1])
