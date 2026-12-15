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
