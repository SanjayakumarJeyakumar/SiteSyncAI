from pathlib import Path
from PIL import Image, ImageDraw
import math

folder = Path("datasets/site_images")
files = list(folder.glob("*.jpg"))

thumb_width = 300
thumb_height = 200
label_height = 35
columns = 2
rows = math.ceil(len(files) / columns)

sheet = Image.new(
    "RGB",
    (columns * thumb_width, rows * (thumb_height + label_height)),
    "white"
)

draw = ImageDraw.Draw(sheet)

for index, file in enumerate(files):
    image = Image.open(file).convert("RGB")
    image.thumbnail((thumb_width, thumb_height))

    x = (index % columns) * thumb_width
    y = (index // columns) * (thumb_height + label_height)

    sheet.paste(image, (x, y))
    draw.text(
        (x + 5, y + thumb_height + 5),
        file.name[:42],
        fill="black"
    )

output = Path("storage/processed/site_images_contact_sheet.jpg")
output.parent.mkdir(parents=True, exist_ok=True)
sheet.save(output)

print("Saved:", output.resolve())