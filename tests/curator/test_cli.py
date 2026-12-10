import pytest

from ocellio.curator.run import build_parser


def test_parser_parses_consolidation_with_defaults():
    ns = build_parser().parse_args(["consolidation", "--context", "dev"])
    assert ns.mechanic == "consolidation" and ns.context == "dev"
    assert ns.sim == 0.92 and ns.title == 0.80


def test_parser_requires_context():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["consolidation"])


def test_parser_rejects_unknown_mechanic():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["bogus", "--context", "dev"])
