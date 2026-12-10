from uuid import UUID
from ocellio.domain.ids import new_id


def test_new_id_is_uuid():
    assert isinstance(new_id(), UUID)


def test_new_ids_are_time_ordered():
    ids = [new_id() for _ in range(100)]
    assert ids == sorted(ids), "uuidv7 ids must be monotonically increasing"


def test_new_ids_are_unique():
    assert len({new_id() for _ in range(1000)}) == 1000
