from types import SimpleNamespace as P

from soroka.pipeline.control import document_tier


def test_accepted_pages_do_not_set_the_document_badge():
    assert document_tier([P(tier="medium", reviewed=True, status="ready")]) == "high"
    assert document_tier([P(tier="low", reviewed=True, status="ready"),
                          P(tier="medium", reviewed=False, status="ready")]) == "medium"
    assert document_tier([P(tier="high", reviewed=False, status="ready")]) == "high"


def test_a_failed_page_counts_even_when_accepted():
    assert document_tier([P(tier="low", reviewed=True, status="error")]) == "low"
