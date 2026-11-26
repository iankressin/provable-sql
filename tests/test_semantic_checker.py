import hashlib

from verielt.static_analysis.lineage import sql_fingerprints


def test_canonical_fingerprint_ignores_layout_comments_and_case() -> None:
    plain = b"SELECT o.order_date AS day FROM orders o"
    restyled = b"select  O.Order_Date as DAY -- the day\nfrom Orders O"
    renamed = b"SELECT o.order_date AS date FROM orders o"

    raw, canonical = sql_fingerprints(plain)

    assert raw == hashlib.sha256(plain).hexdigest()
    assert sql_fingerprints(restyled) == (hashlib.sha256(restyled).hexdigest(), canonical)
    assert sql_fingerprints(renamed)[1] != canonical
