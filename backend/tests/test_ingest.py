import io
import zipfile

import pytest
from fastapi import HTTPException

from soroka.api.ingest import _parse_meta
from soroka.formats import MAX_FILE_SIZE, accepted_name, sniff
from soroka.ingest import decode_name, expand_zip, with_extension


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_sniff_by_content_not_name():
    assert sniff("x.txt", b"%PDF-1.7 ...")[0] == "pdf"
    assert sniff("x.pdf", b"\xff\xd8\xff\xe0 jpeg")[0] == "image"
    assert sniff("x.docx", b"PK\x03\x04rest")[0] == "office"
    assert sniff("x.zip", b"PK\x03\x04rest")[0] == "zip"
    assert sniff("x.html", b"<html>")[0] == "unsupported"
    assert sniff("notes.txt", b"hello")[0] == "text"


def test_accepted_names():
    assert accepted_name("Scan.JPG") and accepted_name("a.pdf") and accepted_name("b.zip")
    assert not accepted_name("evil.html") and not accepted_name("x.svg") and not accepted_name("noext")


def test_decode_name_and_extension():
    assert decode_name("%D0%96%20N%C2%BA.pdf") == "Ж Nº.pdf"
    assert decode_name("100%.pdf") == "100%.pdf"
    assert with_extension("Contract", "x.pdf") == "Contract.pdf"
    assert with_extension("Contract.PDF", "x.pdf") == "Contract.PDF"


def test_expand_zip_keeps_folders_and_skips_junk():
    data = _zip({"a/b/doc.pdf": b"%PDF-1", "__MACOSX/a/._doc.pdf": b"x", "a/.DS_Store": b"x", "top.jpg": b"\xff\xd8\xff"})
    files, skipped = expand_zip(data)
    assert [(parts, f.filename) for parts, f in files] == [(["a", "b"], "doc.pdf"), ([], "top.jpg")]
    assert skipped == []


def test_expand_zip_refuses_oversized_entry_without_inflating(monkeypatch):
    monkeypatch.setattr("soroka.ingest.MAX_FILE_SIZE", 1000)
    files, skipped = expand_zip(_zip({"big.pdf": b"0" * 5000, "ok.pdf": b"%PDF"}))
    assert [f.filename for _, f in files] == ["ok.pdf"]
    assert skipped == [{"filename": "big.pdf", "reason": "file_too_large"}]


def test_parse_meta_types():
    md = _parse_meta('{"folder_id": "7", "tag_ids": [1, "2"], "combine": 1, "unknown": 5, "title": "x"}')
    assert (md.folder_id, md.tag_ids, md.combine, md.title) == (7, [1, 2], True, "x")
    for bad in ('{"tag_ids": "12"}', '{"location": [1]}', '{"title": {"a": 1}}', "[]", "not json"):
        with pytest.raises(HTTPException):
            _parse_meta(bad)


def test_size_limit_constant_matches_ui():
    assert MAX_FILE_SIZE == 100 * 1024 ** 2  # frontend/src/components/Upload.tsx MAX_FILE_MB


def test_csv_separator_detection():
    from soroka.pipeline.sources import _csv_for_libreoffice, csv_separator

    assert csv_separator("a,b,c\n1,2,3\n") == ","
    assert csv_separator("Товар;Сумма\nМолоко;89,50\nХлеб;45,00\n") == ";"  # decimal commas are not separators
    assert csv_separator("x\ty\n1\t2\n") == "\t"
    assert csv_separator('"ул. Ленина, 5";Москва\n"a, b";c\n') == ";"  # commas inside quotes do not count
    assert csv_separator("single column\nvalue\n") == ","
    data, opt = _csv_for_libreoffice("Товар;Сумма\nСыр;350,25\n".encode("cp1251"))
    assert data.decode("utf-8").startswith("Товар;Сумма") and opt.endswith(":59,34,76,1")


def test_in_file_sources_read_alike(tmp_path):
    import hashlib

    from soroka.ingest import InFile

    data = bytes(range(256)) * 5000  # over one chunk
    p = tmp_path / "f.bin"
    p.write_bytes(data)
    with open(p, "rb") as fh:
        z, _ = expand_zip(_zip({"f.bin": data}))
        for f in (InFile("f.bin", data), InFile("f.bin", path=str(p)), InFile("f.bin", fileobj=fh), z[0][1]):
            assert f.size() == len(data) and f.head() == data[:1024]
            assert b"".join(f.chunks()) == data and f.sha() == hashlib.sha256(data).hexdigest()


def test_zip_entries_are_not_unpacked_until_read():
    files, _ = expand_zip(_zip({"a.pdf": b"%PDF-1"}))
    f = files[0][1]
    assert f.data is None and f.zip_entry is not None and f.head() == b"%PDF-1"


def test_streamed_original_is_checked_against_its_hash():
    import hashlib

    from soroka.storage import storage

    data = b"content " * 1000
    sha = hashlib.sha256(data).hexdigest()
    key = storage().put_original_chunks(iter([data[:10], data[10:]]), sha)
    assert storage().get(key) == data
    with pytest.raises(ValueError):
        storage().put_original_chunks(iter([b"other"]), hashlib.sha256(b"different").hexdigest())


def test_control_characters_are_dropped_from_names_and_meta():
    """A NUL in a file name or a meta field failed the database insert after the file was written (a 500, the
    document lost, the file left on disk)."""
    assert decode_name("a%00b.txt") == "ab.txt" and decode_name("a\x00b\x1f.txt") == "ab.txt"
    md = _parse_meta('{"title": "t\\u0000", "caption": "line 1\\nline 2\\u0007", "extra": {"k\\u0000": ["v\\u0000"]}}')
    assert (md.title, md.caption, md.extra) == ("t", "line 1\nline 2", {"k": ["v"]})


def test_no_folders_above_from_a_zip():
    files, _ = expand_zip(_zip({"../../escape.txt": b"x", "a/./../b/doc.pdf": b"%PDF-1"}))
    assert [(parts, f.filename) for parts, f in files] == [([], "escape.txt"), (["a", "b"], "doc.pdf")]


def test_zip_listing_too_many_files_is_refused_before_it_is_read(monkeypatch):
    from soroka import ingest
    monkeypatch.setattr(ingest, "MAX_ZIP_FILES", 3)
    expand_zip(_zip({f"{i}.txt": b"x" for i in range(3)}))
    with pytest.raises(ingest.ZipTooLarge):
        expand_zip(_zip({f"{i}.txt": b"x" for i in range(4)}))
    monkeypatch.setattr(ingest, "MAX_ZIP_DIRECTORY", 100)
    with pytest.raises(ingest.ZipTooLarge):
        expand_zip(_zip({f"{'long name ' * 5}{i}.txt": b"x" for i in range(2)}))


def test_ole_files_only_as_office_documents():
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 24
    assert sniff("old.doc", ole) == ("office", "application/msword")
    assert sniff("Sheet.XLS", ole) == ("office", "application/vnd.ms-excel")
    assert sniff("locked.docx", ole)[0] == "office"  # a password-protected new one
    assert sniff("setup.msi", ole)[0] == "unsupported" and sniff("mail.msg", ole)[0] == "unsupported"
    assert sniff("noname", ole) == ("office", "application/msword")


def test_originals_are_handed_out_with_an_extension_that_matches_the_content():
    from soroka.api.documents import _safe_name
    from soroka.formats import download_name
    assert download_name("Invoice.hta", "image/jpeg") == "Invoice.hta.jpg"
    assert download_name("scan.JPEG", "image/jpeg") == "scan.JPEG"
    assert download_name("noname", "application/msword") == "noname.doc"
    assert download_name("../../../tmp/x.pdf", "application/pdf") == "x.pdf"
    assert download_name("..\\evil.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document") \
        == "evil.docx"
    assert download_name("", "image/png") == "file.png"
    assert _safe_name("..") == "_" and _safe_name(".") == "_" and _safe_name("a\x00b") == "ab"
    assert _safe_name("x" * 300 + ".pdf", 200) == "x" * 196 + ".pdf"
