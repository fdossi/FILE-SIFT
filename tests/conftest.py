"""Shared synthetic file generators for FILE-SIFT pytest suite."""

import zipfile
from pathlib import Path

import fitz
from PIL import Image, ImageDraw


def make_pdf(
    path: Path,
    pages_text: list[str],
    metadata: dict | None = None,
    page_shapes: list[tuple[int, int, int, int, tuple[float, float, float]]] | None = None,
) -> Path:
    """Create a synthetic PDF with explicit per-page text and optional distinct drawings."""
    doc = fitz.open()
    for idx, text in enumerate(pages_text):
        page = doc.new_page(width=595, height=842)
        if page_shapes and idx < len(page_shapes) and page_shapes[idx] is not None:
            x0, y0, x1, y1, color = page_shapes[idx]
            page.draw_rect(fitz.Rect(x0, y0, x1, y1), color=color, fill=color)
        if text:
            rc = page.insert_textbox(fitz.Rect(36, 36, 559, 806), text, fontsize=9)
            assert rc >= 0, f"Synthetic PDF page {idx} text overflowed textbox (rc={rc})"
    if metadata:
        doc.set_metadata(metadata)
    doc.save(str(path))
    doc.close()
    return path


def make_patterned_image(
    path: Path,
    size: tuple[int, int] = (256, 256),
    seed_variant: int = 0,
    fmt: str | None = None,
    quality: int = 90,
) -> Path:
    """Create an image with strong geometric luminance structure suitable for perceptual dHash."""
    img = Image.new("RGB", size, color=(240, 240, 240))
    draw = ImageDraw.Draw(img)
    w, h = size
    if seed_variant == 0:
        draw.rectangle([0, 0, w // 2, h // 2], fill=(20, 40, 120))
        draw.rectangle([w // 2, h // 2, w, h], fill=(180, 30, 30))
        draw.ellipse([w // 4, h // 4, (3 * w) // 4, (3 * h) // 4], fill=(40, 160, 80))
        draw.line([(0, h), (w, 0)], fill=(10, 10, 10), width=max(4, w // 32))
    else:
        # Completely different visual pattern
        for band in range(0, h, max(8, h // 8)):
            shade = 20 if (band // max(8, h // 8)) % 2 == 0 else 220
            draw.rectangle([0, band, w, band + max(8, h // 8)], fill=(shade, shade, 50))
        draw.polygon([(w // 2, 10), (w - 10, h - 10), (10, h - 10)], fill=(200, 50, 180))

    save_kwargs = {}
    if (fmt or path.suffix.lstrip(".")).upper() in {"JPG", "JPEG"}:
        save_kwargs["quality"] = quality
    img.save(path, format=fmt, **save_kwargs)
    return path


def make_docx_zip(path: Path, paragraphs: list[str], extra_comment: str = "") -> Path:
    """Create a minimal valid .docx OOXML archive without relying on external fixtures."""
    body_xml = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)
        if extra_comment:
            zf.comment = extra_comment.encode("utf-8")
    return path


def make_xlsx_zip(path: Path, cell_texts: list[str], extra_comment: str = "") -> Path:
    """Create a minimal valid .xlsx OOXML archive with sharedStrings + sheet1."""
    si_xml = "".join(f"<si><t>{t}</t></si>" for t in cell_texts)
    shared = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{si_xml}</sst>'
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData><row r='1'><c r='A1' t='s'><v>0</v></c></row></sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        if extra_comment:
            zf.comment = extra_comment.encode("utf-8")
    return path


def make_pptx_zip(path: Path, slide_texts: list[str], extra_comment: str = "") -> Path:
    """Create a minimal valid .pptx OOXML archive with numbered slides."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, text in enumerate(slide_texts, start=1):
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml)
        if extra_comment:
            zf.comment = extra_comment.encode("utf-8")
    return path
