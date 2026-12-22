"""File type detection by content (magic bytes) with extension fallback."""
import os

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp", ".gif", ".avif"}
OFFICE_EXT = {".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp", ".rtf", ".txt", ".csv"}
ZIP_OFFICE = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
# OLE files that are documents: the old Office formats (and their templates and slide shows), and password-protected
# new ones. Any other OLE file (an .msi installer, an Outlook message) was taken as a Word document, and handed out
# again under its own name.
OLE_OFFICE = {".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot", ".docx", ".xlsx", ".pptx"}
# what can be uploaded: the types above, PDF, and zip archives (unpacked, each file inside checked again).
# The UI checks the same list and limit before uploading (frontend/src/components/Upload.tsx: ACCEPT_EXT, MAX_FILE_MB).
ACCEPT_EXT = IMAGE_EXT | OFFICE_EXT | {".pdf", ".zip"}
MAX_FILE_SIZE = 100 * 1024 ** 2  # per file (a zip counts as one file; files inside it are checked too)


def accepted_name(filename: str) -> bool:
    """Upload pre-check by the name alone; the content is checked again on ingest (sniff)."""
    return os.path.splitext(filename.lower())[1] in ACCEPT_EXT


def sniff(filename: str, data: bytes) -> tuple[str, str]:
    """Returns (kind, mime). kind: image | pdf | office | text | zip | unsupported"""
    ext = os.path.splitext(filename.lower())[1]
    h = data[:32]
    if h.startswith(b"%PDF") or b"%PDF-" in data[:1024]:
        return "pdf", "application/pdf"
    if h.startswith(b"\xff\xd8\xff"):
        return "image", "image/jpeg"
    if h.startswith(b"\x89PNG"):
        return "image", "image/png"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "image", "image/webp"
    if h[:4] in (b"II*\x00", b"MM\x00*"):
        return "image", "image/tiff"
    if h[:2] == b"BM":
        return "image", "image/bmp"
    if h[:6] in (b"GIF87a", b"GIF89a"):
        return "image", "image/gif"
    if h[4:8] == b"ftyp":
        brand = h[8:12]
        if brand in (b"avif", b"avis"):
            return "image", "image/avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis", b"hevc"):
            return "image", "image/heic"
    if h.startswith(b"PK\x03\x04"):
        if ext in ZIP_OFFICE:
            return "office", _office_mime(ext)
        return "zip", "application/zip"
    if h.startswith(b"\xd0\xcf\x11\xe0"):  # OLE: doc/xls/ppt
        if ext in OLE_OFFICE:
            return "office", _office_mime(ext)
        if not ext:  # a Word file that lost its name on the way: handed out as .doc (download_name)
            return "office", "application/msword"
        return "unsupported", "application/octet-stream"
    if h.startswith(b"{\\rtf"):
        return "office", "application/rtf"
    if ext == ".txt":  # plain text: shown as text, not converted to PDF and rendered
        return "text", "text/plain"
    if ext == ".csv":  # converted by LibreOffice like a spreadsheet (keeps the table layout)
        return "office", "text/csv"
    return "unsupported", "application/octet-stream"


def _office_mime(ext: str) -> str:
    return {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".odt": "application/vnd.oasis.opendocument.text",
        ".ods": "application/vnd.oasis.opendocument.spreadsheet",
        ".odp": "application/vnd.oasis.opendocument.presentation",
        ".doc": "application/msword", ".dot": "application/msword", ".xls": "application/vnd.ms-excel",
        ".xlt": "application/vnd.ms-excel", ".ppt": "application/vnd.ms-powerpoint",
        ".pps": "application/vnd.ms-powerpoint", ".pot": "application/vnd.ms-powerpoint", ".rtf": "application/rtf",
    }.get(ext, "application/octet-stream")


# the extensions each stored type may be handed out with; the first is added to a name with none of them
_MIME_EXT = {
    "application/pdf": (".pdf",), "image/jpeg": (".jpg", ".jpeg", ".jpe", ".jfif"), "image/png": (".png",),
    "image/webp": (".webp",), "image/tiff": (".tif", ".tiff"), "image/bmp": (".bmp",), "image/gif": (".gif",),
    "image/avif": (".avif",), "image/heic": (".heic", ".heif"), "text/plain": (".txt",), "text/csv": (".csv",),
    "application/msword": (".doc", ".dot"), "application/vnd.ms-excel": (".xls", ".xlt"),
    "application/vnd.ms-powerpoint": (".ppt", ".pps", ".pot"), "application/rtf": (".rtf",),
    **{_office_mime(e): (e,) for e in ZIP_OFFICE},
}


_KNOWN_EXTS = {e for exts in _MIME_EXT.values() for e in exts}


def title_stem(title: str) -> str:
    """A document's title without the file extension it usually ends in (titles are taken from the file's name):
    the name its downloads are given, with their own extension. "Papa, Moldova, VUT.pdf" was downloaded as
    "Papa, Moldova, VUT.pdf.pdf". Only known file types are taken off ("Report v1.2" stays as it is)."""
    stem, ext = os.path.splitext(title or "")
    return stem if ext.lower() in _KNOWN_EXTS and stem.strip(" .") else (title or "")


def download_name(filename: str, mime: str) -> str:
    """The name a stored original is handed out under: no folder parts ("../../x" came in as a name), and an
    extension that matches the content it was stored as. The sender's name was used as it was, so a photo sent as
    "Invoice.hta" was saved as a program by whoever downloaded it; now it is "Invoice.hta.jpg"."""
    name = os.path.basename((filename or "").replace("\\", "/")) or "file"
    exts = _MIME_EXT.get(mime)
    if exts and os.path.splitext(name)[1].lower() not in exts:
        name += exts[0]
    return name
