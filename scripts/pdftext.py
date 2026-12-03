# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf>=1.24"]
# ///
"""PDF -> plain text with page markers ([[page N]]), so readers can cite locations.

Run via `uv run --script pdftext.py in.pdf out.txt` (uv installs PyMuPDF into a cached env).
Prints the page count on success.
"""
import sys

import fitz  # PyMuPDF


def main():
    src, dst = sys.argv[1], sys.argv[2]
    doc = fitz.open(src)
    parts = []
    for i, page in enumerate(doc, 1):
        parts.append(f"\n\n[[page {i}]]\n")
        parts.append(page.get_text("text", sort=True))
    text = "".join(parts)
    with open(dst, "w", encoding="utf-8") as f:
        f.write(text)
    print(doc.page_count)


if __name__ == "__main__":
    main()
