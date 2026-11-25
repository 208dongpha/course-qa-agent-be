"""PDF document loader module using PyMuPDF4LLM."""

from pathlib import Path
from typing import Any

import pymupdf
import pymupdf4llm
import pypdfium2 as pdfium
from PIL import Image


def extract_raw_embedded_images(file_path: str, min_size: int = 60) -> dict[str, Image.Image]:
    """Extract raw embedded images from a PDF file.

    Args:
        file_path (str): The path to the PDF file.
        min_size (int, optional): Minimum width and height of the image to be extracted. Defaults to 60.

    Returns:
        dict[str, Image.Image]: A dictionary mapping image filenames to PIL Image objects.
    """
    doc = pdfium.PdfDocument(str(file_path))
    images = {}
    for p_idx, page in enumerate(doc):
        img_idx = 0
        for obj in page.get_objects():
            if obj.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE:  # type: ignore
                bitmap = obj.get_bitmap()  # type: ignore
                if bitmap.width >= min_size and bitmap.height >= min_size:
                    images[f"_page_{p_idx}_embedded_{img_idx}.png"] = bitmap.to_pil()
                    img_idx += 1
    return images


def _extract_pdf_outline(file_path: Path) -> list[list[Any]]:
    """Extract native PDF outline entries as [level, title, page] rows."""
    try:
        with pymupdf.open(file_path) as doc:
            return doc.get_toc(simple=True)
    except (OSError, RuntimeError, ValueError):
        # An unreadable bookmark tree still permits text-based routing.
        return []


def pdf_loader(file_path: str | Path, extract_images: bool = True) -> dict[str, Any]:
    """Load and parse a PDF file into Markdown with preserved headings using PyMuPDF4LLM.

    Args:
        file_path (str | Path): The path to the PDF file.
        extract_images (bool): Whether to extract embedded images. Defaults to True.

    Returns:
        dict[str, Any]: A dictionary containing markdown, metadata, and extracted images.

    Raises:
        FileNotFoundError: If the PDF file does not exist.
        ValueError: If the PDF file is empty or contains no readable text or images.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {file_path}")

    # Convert PDF to structured Markdown (with font-size-based headings #, ##, etc.)
    pages = pymupdf4llm.to_markdown(str(path), page_chunks=True)
    if isinstance(pages, list):
        markdown_pages = []
        has_text = False
        for idx, p in enumerate(pages, start=1):
            if isinstance(p, dict):
                page_num = p.get("metadata", {}).get("page", idx)
                text = p.get("text", "")
                has_text = has_text or bool(text.strip())
                markdown_pages.append(f"<!-- Page number: {page_num} -->\n{text}")
        markdown_content = "\n\n".join(markdown_pages)
    else:
        markdown_content = str(pages)
        has_text = bool(markdown_content.strip())

    images: dict[str, Image.Image] = {}
    if extract_images:
        images = extract_raw_embedded_images(str(path))

    if not has_text and not images:
        raise ValueError(f"PDF file '{path.name}' is empty or contains no readable text/images.")

    metadata = {
        "source": str(path),
        "file_name": path.name,
        "extension": path.suffix.lower(),
        "type": "pdf",
        "loader": "pymupdf4llm",
        "outline": _extract_pdf_outline(path),
    }

    return {
        "markdown": markdown_content,
        "metadata": metadata,
        "images": images,
    }
