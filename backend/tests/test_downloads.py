import io
import zipfile

from soroka.api import documents as D
from soroka.storage import storage


class _NoDB:
    def rollback(self):
        pass

    def close(self):
        pass


def test_zip_stream_is_valid_and_cleans_up(monkeypatch):
    monkeypatch.setattr(D, "SessionLocal", _NoDB)
    storage().put("t/a.bin", b"x" * 3_000_000)
    storage().put("t/b.txt", b"hello " * 100)
    made = storage().root / "tmp"
    made.mkdir(exist_ok=True)

    def pdf(db):
        p = made / "made.pdf"
        p.write_bytes(b"%PDF-1.4")
        return p

    entries = [("a.bin", "t/a.bin"), ("b.txt", "t/b.txt"), ("B.txt", "t/b.txt"), ("raw.txt", b"raw"),
               ("doc.pdf", pdf), ("none.pdf", lambda db: None), ("gone", "t/missing")]
    chunks = list(D._zip_stream(entries))
    z = zipfile.ZipFile(io.BytesIO(b"".join(chunks)))
    assert z.testzip() is None
    assert z.namelist() == ["a.bin", "b.txt", "B (2).txt", "raw.txt", "doc.pdf"]
    assert len(z.read("a.bin")) == 3_000_000 and z.read("doc.pdf") == b"%PDF-1.4"
    assert not (made / "made.pdf").exists()
    assert max(len(c) for c in chunks) < 4 * 1024 ** 2  # sent in pieces, not held whole


def test_safe_name():
    assert D._safe_name('a/b:c*?"<>|\n') == "abc"
    assert D._safe_name("") == "document"


def test_storage_refuses_paths_outside_root():
    import pytest
    with pytest.raises(ValueError):
        storage().path("../etc/passwd")


def test_title_stem_takes_off_a_known_file_extension_only():
    from soroka.formats import title_stem
    assert title_stem("Papa, Moldova, VUT.pdf") == "Papa, Moldova, VUT"  # was downloaded as "….pdf.pdf"
    assert title_stem("scan.JPEG") == "scan" and title_stem("Contract.docx") == "Contract"
    assert title_stem("Report v1.2") == "Report v1.2"  # not a file type
    assert title_stem("Invoice") == "Invoice" and title_stem(".pdf") == ".pdf" and title_stem("") == ""
