from ocellio.auth.tokens import generate_webhook_token, hash_token


def test_webhook_token_shape_and_uniqueness():
    a = generate_webhook_token()
    b = generate_webhook_token()
    assert a.startswith("whk_")
    assert len(a) == len("whk_") + 32
    assert a != b
    # hashable like any token
    assert len(hash_token(a)) == 64
