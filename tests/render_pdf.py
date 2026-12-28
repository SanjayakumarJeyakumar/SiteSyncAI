
from pathlib import Path
import pymupdf

pdf_path = Path("tests/ocr_samples/SiteSyncAI_Sample_01_BOQ.pdf")
output_dir = Path("tests/ocr_samples/rendered")

output_dir.mkdir(parents=True, exist_ok=True)

if not pdf_path.exists():
    raise FileNotFoundError(pdf_path)

document = pymupdf.open(pdf_path)

for page_number, page in enumerate(document, start=1):

    # Render PDF page at 300 DPI
    pixmap = page.get_pixmap(
        dpi=300,
        colorspace=pymupdf.csRGB,
        alpha=False
    )

    image_path = output_dir / f"boq_page_{page_number}.png"

    pixmap.save(image_path)

    print(f"Rendered page: {page_number}")
    print(f"Image: {image_path}")
    print(f"Dimensions: {pixmap.width} x {pixmap.height}")
    print(f"File size: {image_path.stat().st_size:,} bytes")

document.close()

print("\nPDF rendering completed.")
