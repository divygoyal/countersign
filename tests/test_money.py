import pytest

from countersign.money import MoneyError, fmt, parse_amount, try_parse


@pytest.mark.parametrize(
    "text,pence",
    [
        ("£1,312.00", 131200),
        ("1312", 131200),
        ("1312.5", 131250),
        ("(42.10)", -4210),
        ("-£5.00", -500),
        ("GBP 18,400.00", 1840000),
        ("�94.20", 9420),  # a damaged "£", as in Trap Pack file 07
        ("£0.99", 99),
    ],
)
def test_parses_printed_amounts(text, pence):
    assert parse_amount(text) == pence


@pytest.mark.parametrize("bad", ["", "abc", "1,31,2.00", "12.345", "£", "1.2.3", "12,34", "1e5"])
def test_refuses_to_guess(bad):
    with pytest.raises(MoneyError):
        parse_amount(bad)


def test_format():
    assert fmt(131200) == "$1,312.00"
    assert fmt(-4210) == "-$42.10"
    assert fmt(5) == "$0.05"
    assert fmt(131200, "£") == "£1,312.00"  # another symbol can be asked for by name


def test_a_run_prints_the_owners_symbol(monkeypatch):
    """currency_symbol in the owner's rulebook is the symbol on every alert, email and report of that run."""
    import countersign.money as money

    monkeypatch.setattr(money, "SYMBOL", "$")  # put back when the test ends
    money.use_symbol("€")
    assert fmt(4210) == "€42.10"
    money.use_symbol("")  # an empty setting changes nothing
    assert fmt(4210) == "€42.10"


def test_try_parse():
    assert try_parse(None) is None
    assert try_parse("forty") is None
    assert try_parse("£40") == 4000
