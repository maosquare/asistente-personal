import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader

WORD_NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(frozen=True)
class ExtractedContent:
    content: str
    extractable: bool


class ContentTooLargeError(Exception):
    pass


def _extract_docx(path: Path | BytesIO, max_size_bytes: int) -> ExtractedContent:
    with zipfile.ZipFile(path) as archive:
        document_info = archive.getinfo("word/document.xml")
        if document_info.file_size > max_size_bytes:
            raise ContentTooLargeError
        with archive.open(document_info) as document_xml:
            root = ElementTree.parse(document_xml).getroot()

    paragraphs = []
    for paragraph in root.iter(f"{WORD_NAMESPACE}p"):
        text = "".join(
            node.text or "" for node in paragraph.iter(f"{WORD_NAMESPACE}t")
        )
        if text:
            paragraphs.append(text)
    content = "\n".join(paragraphs)
    return ExtractedContent(content, bool(content.strip()))


def _extract_pdf(path: Path | BytesIO, max_size_bytes: int) -> ExtractedContent:
    reader = PdfReader(path, strict=False)
    if reader.is_encrypted:
        return ExtractedContent("", False)

    pages = []
    content_size = 0
    for page in reader.pages:
        text = page.extract_text() or ""
        content_size += len(text.encode("utf-8"))
        if content_size > max_size_bytes:
            raise ContentTooLargeError
        if text:
            pages.append(text)
    content = "\n".join(pages)
    return ExtractedContent(content, bool(content.strip()))


def extract_content(
    path: Path, max_size_bytes: int
) -> ExtractedContent | None:
    extension = path.suffix.lower()
    if extension in {".txt", ".md"}:
        with path.open("rb") as file:
            content = file.read(max_size_bytes + 1)
        if len(content) > max_size_bytes:
            raise ContentTooLargeError
        return ExtractedContent(content.decode("utf-8", errors="replace"), True)
    if extension == ".pdf":
        return _extract_pdf(path, max_size_bytes)
    if extension == ".docx":
        return _extract_docx(path, max_size_bytes)
    return None


def extract_content_from_bytes(
    content: bytes, extension: str, max_size_bytes: int
) -> ExtractedContent | None:
    if len(content) > max_size_bytes:
        raise ContentTooLargeError
    extension = extension.lower()
    if extension in {".txt", ".md"}:
        return ExtractedContent(content.decode("utf-8", errors="replace"), True)
    if extension == ".pdf":
        return _extract_pdf(BytesIO(content), max_size_bytes)
    if extension == ".docx":
        return _extract_docx(BytesIO(content), max_size_bytes)
    return None
