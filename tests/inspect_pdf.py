
from pathlib import Path
import pymupdf

# Locate the sample BOQ PDF
pdf_path = Path("tests/ocr_samples/SiteSyncAI_Sample_01_BOQ.pdf")

if not pdf_path.exists():
    raise FileNotFoundError(f"PDF not found: {pdf_path.resolve()}")

# Open the PDF
document = pymupdf.open(pdf_path)

print("=" * 50)
print("PDF DOCUMENT INFORMATION")
print("=" * 50)

print("File:", pdf_path.name)
print("Number of pages:", document.page_count)
print("Metadata:", document.metadata)

# Inspect every page
for page_number, page in enumerate(document, start=1):

    print(f"\n{'=' * 50}")
    print(f"PAGE {page_number}")
    print("=" * 50)

    # Get page dimensions
    print("Page dimensions:", page.rect)

    # Extract embedded digital text
    text = page.get_text("text")

    print("\nEXTRACTED TEXT:")
    print(text if text.strip() else "No embedded text found.")

    # Check whether the page contains images
    images = page.get_images(full=True)

    print("\nEmbedded image count:", len(images))

document.close()

print("\nPDF inspection completed.")

