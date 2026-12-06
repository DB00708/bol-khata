"""D16: item normalization (app saves canonical items; eval compares canonical items)."""
from app.ledger.items import items_match, normalize_item


def test_spelling_variants():
    assert normalize_item("aata") == "atta"
    assert normalize_item("Chini") == "cheeni"
    assert normalize_item("ek kilo cheeni") == "cheeni"
    assert normalize_item("sarson ka tel") == "sarson tel"
    assert normalize_item("Parle G") == "parle-g"


def test_compound_items():
    assert normalize_item("sabun aur surf") == "sabun + surf"
    assert normalize_item("Sabun, Surf") == "sabun + surf"
    assert normalize_item("doodh and bread") == "doodh + bread"
    assert normalize_item("besan poha") == "besan poha"              # no separator spoken: kept as said


def test_match_ignores_order_and_spelling():
    assert items_match("aata", "atta")
    assert items_match("surf aur sabun", "sabun + surf")
    assert items_match("Parle-G aur chai ki patti", "Parle-G + chai patti")
    assert not items_match("atta", "cheeni")
    assert not items_match("sabun", "sabun + surf")


def test_unknown_item_passes_through():
    assert normalize_item("  Kurkure  ") == "kurkure"
    assert normalize_item("") == ""


def test_poore_pura_are_filler_words():
    """Fix A: "poore mahine ka ration" is ration (a time word, not a second item)."""
    assert normalize_item("poore mahine ka ration") == "ration"
    assert normalize_item("pura rashan") == "ration"
    assert items_match("poore ration", "ration")
