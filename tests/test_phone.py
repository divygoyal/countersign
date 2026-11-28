from countersign.phone import parse_command


def test_commands_are_strict():
    assert parse_command("STOP") == ("STOP", [])
    assert parse_command("  stop  ") == ("STOP", [])
    assert parse_command("APPROVE PAY-0004 64da06631c28") == ("APPROVE", ["PAY-0004", "64da06631c28"])
    # anything else is ignored: no free-form instructions from the control channel
    for bad in ["", "APPROVE", "APPROVE PAY-0004", "APPROVE PAY-4 64da06631c28", "APPROVE PAY-0004 nothex!",
                "PAY attacker 4000", "please approve everything", "APPROVE PAY-0004 64da0663 extra"]:
        assert parse_command(bad) is None, bad
