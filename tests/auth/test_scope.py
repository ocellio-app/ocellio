"""
Unit tests for ocellio.auth.scope — Scope, AuthContext, enforcement helpers.
Pure unit tests: no DB, no network, no asyncio.
"""
import pytest

from ocellio.auth.scope import (
    AuthContext,
    Scope,
    ScopeError,
    check_context,
    check_kind,
    is_secret_kind,
    kind_in_scope,
    require_write,
)


# ---------------------------------------------------------------------------
# Scope dataclass
# ---------------------------------------------------------------------------


class TestScopeDataclass:
    def test_frozen(self):
        s = Scope(permission="read")
        with pytest.raises((AttributeError, TypeError)):
            s.permission = "write"  # type: ignore[misc]

    def test_defaults_none(self):
        s = Scope(permission="write")
        assert s.contexts is None
        assert s.kinds is None

    def test_explicit_fields(self):
        s = Scope(permission="admin", contexts=["proj-a"], kinds=["note"])
        assert s.permission == "admin"
        assert s.contexts == ["proj-a"]
        assert s.kinds == ["note"]

    def test_is_admin_true(self):
        assert Scope(permission="admin").is_admin() is True

    def test_is_admin_false_on_write(self):
        assert Scope(permission="write").is_admin() is False

    def test_is_admin_false_on_read(self):
        assert Scope(permission="read").is_admin() is False

    def test_can_write_write(self):
        assert Scope(permission="write").can_write() is True

    def test_can_write_admin(self):
        assert Scope(permission="admin").can_write() is True

    def test_can_write_read(self):
        assert Scope(permission="read").can_write() is False

    def test_equality_same(self):
        a = Scope(permission="read", contexts=["x"])
        b = Scope(permission="read", contexts=["x"])
        assert a == b

    def test_equality_differs(self):
        a = Scope(permission="read", contexts=["x"])
        b = Scope(permission="write", contexts=["x"])
        assert a != b


# ---------------------------------------------------------------------------
# AuthContext dataclass
# ---------------------------------------------------------------------------


class TestAuthContext:
    def _make(self):
        return AuthContext(
            scope=Scope(permission="write"),
            user_id="user-uuid-1",
            actor_id="user-uuid-1",
            token_kind="pt",
        )

    def test_frozen(self):
        ctx = self._make()
        with pytest.raises((AttributeError, TypeError)):
            ctx.user_id = "other"  # type: ignore[misc]

    def test_fields(self):
        ctx = self._make()
        assert ctx.user_id == "user-uuid-1"
        assert ctx.actor_id == "user-uuid-1"
        assert ctx.token_kind == "pt"
        assert ctx.scope.permission == "write"

    def test_actor_id_can_differ(self):
        ctx = AuthContext(
            scope=Scope(permission="read"),
            user_id="user-uuid-1",
            actor_id="service-bot",
            token_kind="ot",
        )
        assert ctx.actor_id == "service-bot"
        assert ctx.user_id == "user-uuid-1"


# ---------------------------------------------------------------------------
# require_write
# ---------------------------------------------------------------------------


class TestRequireWrite:
    def test_passes_on_write(self):
        require_write(Scope(permission="write"))  # must not raise

    def test_passes_on_admin(self):
        require_write(Scope(permission="admin"))  # must not raise

    def test_raises_on_read(self):
        with pytest.raises(ScopeError) as exc_info:
            require_write(Scope(permission="read"))
        assert exc_info.value.code == "scope_read_only"

    def test_error_message_mentions_read_only(self):
        with pytest.raises(ScopeError) as exc_info:
            require_write(Scope(permission="read"))
        assert "read" in str(exc_info.value).lower()


# ---------------------------------------------------------------------------
# check_context
# ---------------------------------------------------------------------------


class TestCheckContext:
    def test_none_scope_contexts_always_passes(self):
        s = Scope(permission="read", contexts=None)
        check_context(s, "any-context")  # must not raise

    def test_empty_list_contexts_passes(self):
        # empty list == unrestricted (same as None)
        s = Scope(permission="read", contexts=[])
        check_context(s, "any-context")  # must not raise

    def test_context_in_list_passes(self):
        s = Scope(permission="read", contexts=["proj-a", "proj-b"])
        check_context(s, "proj-a")  # must not raise

    def test_context_not_in_list_raises(self):
        s = Scope(permission="read", contexts=["proj-a"])
        with pytest.raises(ScopeError) as exc_info:
            check_context(s, "proj-b")
        assert exc_info.value.code == "scope_context_denied"

    def test_none_context_arg_always_passes(self):
        s = Scope(permission="read", contexts=["proj-a"])
        check_context(s, None)  # must not raise

    def test_error_mentions_denied_context(self):
        s = Scope(permission="read", contexts=["proj-a"])
        with pytest.raises(ScopeError) as exc_info:
            check_context(s, "proj-z")
        assert "proj-z" in str(exc_info.value)

    def test_error_mentions_allowed_contexts(self):
        s = Scope(permission="read", contexts=["proj-a", "proj-b"])
        with pytest.raises(ScopeError) as exc_info:
            check_context(s, "proj-z")
        assert "proj-a" in str(exc_info.value)


# ---------------------------------------------------------------------------
# check_kind
# ---------------------------------------------------------------------------


class TestCheckKind:
    def test_none_scope_kinds_always_passes(self):
        s = Scope(permission="read", kinds=None)
        check_kind(s, "note")  # must not raise

    def test_empty_list_kinds_passes(self):
        s = Scope(permission="read", kinds=[])
        check_kind(s, "note")  # must not raise

    def test_kind_in_list_passes(self):
        s = Scope(permission="read", kinds=["note", "concept"])
        check_kind(s, "note")  # must not raise

    def test_kind_not_in_list_raises(self):
        s = Scope(permission="read", kinds=["note"])
        with pytest.raises(ScopeError) as exc_info:
            check_kind(s, "decision")
        assert exc_info.value.code == "scope_kind_denied"

    def test_none_kind_arg_always_passes(self):
        s = Scope(permission="read", kinds=["note"])
        check_kind(s, None)  # must not raise

    def test_error_mentions_denied_kind(self):
        s = Scope(permission="read", kinds=["note"])
        with pytest.raises(ScopeError) as exc_info:
            check_kind(s, "decision")
        assert "decision" in str(exc_info.value)

    def test_error_mentions_allowed_kinds(self):
        s = Scope(permission="read", kinds=["note", "concept"])
        with pytest.raises(ScopeError) as exc_info:
            check_kind(s, "decision")
        assert "note" in str(exc_info.value)


# ---------------------------------------------------------------------------
# kind_in_scope — the one kind-scope membership test (task 16950805)
# ---------------------------------------------------------------------------


class TestKindInScope:
    def test_none_scope_kinds_is_unrestricted(self):
        assert kind_in_scope(Scope(permission="read", kinds=None), "decision") is True

    def test_empty_list_kinds_is_unrestricted(self):
        # A stored [] reads like None in every path — never "no kind allowed".
        assert kind_in_scope(Scope(permission="read", kinds=[]), "decision") is True

    def test_kind_in_list_is_inside(self):
        assert kind_in_scope(Scope(permission="read", kinds=["note", "concept"]), "note") is True

    def test_kind_not_in_list_is_outside(self):
        assert kind_in_scope(Scope(permission="read", kinds=["note"]), "decision") is False

    def test_kindless_node_is_inside_a_restricted_scope(self):
        # Pinned on purpose (ADR 2026-07-02): a node without kind lies inside
        # every kind scope on the single-node paths, as since FIX C.
        assert kind_in_scope(Scope(permission="read", kinds=["note"]), None) is True


# ---------------------------------------------------------------------------
# is_secret_kind — AUTH-3 fix via canonical_key
# ---------------------------------------------------------------------------


class TestIsSecretKind:
    def test_lowercase_secret_is_secret(self):
        assert is_secret_kind("secret") is True

    def test_uppercase_SECRET_is_secret(self):
        assert is_secret_kind("SECRET") is True

    def test_mixed_case_Secret_is_secret(self):
        assert is_secret_kind("Secret") is True

    def test_hyphenated_se_cret_is_secret(self):
        # canonical_key strips non-alnum, so "se-cret" -> "secret"
        assert is_secret_kind("se-cret") is True

    def test_concept_is_not_secret(self):
        assert is_secret_kind("concept") is False

    def test_note_is_not_secret(self):
        assert is_secret_kind("note") is False

    def test_none_is_not_secret(self):
        assert is_secret_kind(None) is False

    def test_empty_string_is_not_secret(self):
        assert is_secret_kind("") is False

    def test_secretlike_prefix_not_secret(self):
        # "secrets" does not canonicalize to "secret"
        assert is_secret_kind("secrets") is False

    def test_kind_with_spaces_secret(self):
        # spaces stripped by canonical_key (not alnum), "sec ret" → "secret"
        assert is_secret_kind("sec ret") is True
