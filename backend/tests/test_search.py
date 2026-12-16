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
