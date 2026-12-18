from soroka.search import MAX_PHRASES, MAX_TERMS, parse_query, split_quoted


def test_query_words_are_capped():
    assert len(parse_query(" ".join(f"w{i}" for i in range(100)))) == MAX_TERMS
    assert len(parse_query(".".join(f"w{i}" for i in range(100)))) == MAX_TERMS  # one token, many words
    phrases, _ = split_quoted(" ".join(f'"a{i} b c"' for i in range(10)))
    assert len(phrases) == MAX_PHRASES


def test_query_operators():
    assert parse_query("tax OR налог -draft") == [("AND", "tax"), ("OR", "налог"), ("NOT", "draft")]


def test_greek_words_are_words():
    from soroka.search import prepare
    assert parse_query("Αθήνα συμβόλαιο") == [("AND", "Αθήνα"), ("AND", "συμβόλαιο")]
    assert prepare("οδός Αθήνα") == "οδός Αθήνα"  # no breaks inside Greek words (they were taken for punctuation)


def test_context_hits_are_located_in_their_field():
    from types import SimpleNamespace
    from soroka.search import _plain, locate_hits
    assert _plain("a\x01b\u200bc\x04  d\x05ё") == "a b c d\x05е"  # marks and separators are spaces, ё is е
    ev = SimpleNamespace(chat_name="Семья", sender_name="Мама", sender_phone="", sender_username="", sender_email="",
                         caption="квитанция за свет", platform="whatsapp", extra={}, reply_to=None,
                         context=[{"text": "вот квитанция", "sender": "Папа"}])
    doc = SimpleNamespace(ingest_event=ev, tags=[SimpleNamespace(name="дом/квитанции")])
    hits = ["\x01квитанция\x02 за свет", "вот \x01квитанция\x02", "\x01scan\x02"]
    locators: dict = {}
    first = locate_hits(doc, "context", hits, locators)
    assert [h.get("field") or h["where"] for h in first] == ["caption", "context:0", "title"]
    assert locate_hits(doc, "context", hits, locators) == first  # a kept locator starts from the top again
    assert locate_hits(doc, "context", [], locators) == []


def test_words_past_the_positional_part_are_kept_once():
    from soroka.search import _rest_words
    assert _rest_words("договор аренды", "") == ""
    # words the first part has are left out, the others kept once, ё as е, any case
    assert _rest_words("договор аренды", "Договор ЗЮЗЮКАТРОН ёлка, зюзюкатрон 2023") == "зюзюкатрон елка 2023"


def test_a_document_text_is_split_into_its_pages():
    from soroka.search import ZWSP, page_rows
    # the index of every page is kept (an empty page has no row), each as indexed (ё as е, breaks after punctuation)
    assert page_rows("первая ёлка\n\f\n\n\f\nтретья: IMG_1.jpg") == {0: "первая елка", 2: f"третья:{ZWSP} IMG_{ZWSP}1.{ZWSP}jpg"}
    assert page_rows("") == {}
