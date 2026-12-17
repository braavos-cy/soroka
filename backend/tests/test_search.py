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


def test_hits_are_located_on_their_pages():
    from types import SimpleNamespace
    from soroka.search import _plain, locate_hits
    assert _plain("a\x01b​c\x04  d\x05ё") == "a b c d\x05е"  # marks and separators are spaces, ё is е
    doc = SimpleNamespace(content="первая страница: договор\fвторая\fтретья: договор и договор")
    hits = ["\x01договор\x02", "\x01договор\x02 и договор", "договор и \x01договор\x02"]
    locators: dict = {}
    first = locate_hits(doc, "text", hits, locators)
    assert [h["page"] for h in first] == [0, 2, 2]
    assert locate_hits(doc, "text", hits, locators) == first  # a kept locator starts from the top again
    assert locate_hits(doc, "text", [], locators) == []


def test_words_past_the_positional_part_are_kept_once():
    from soroka.search import _rest_words
    assert _rest_words("договор аренды", "") == ""
    # words the first part has are left out, the others kept once, ё as е, any case
    assert _rest_words("договор аренды", "Договор ЗЮЗЮКАТРОН ёлка, зюзюкатрон 2023") == "зюзюкатрон елка 2023"
