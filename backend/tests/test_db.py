import hashlib

from soroka.db import LOCK_BUCKETS, lock_originals


class _DB:
    def __init__(self):
        self.keys = []

    def execute(self, stmt, params):
        self.keys.append(params["k"])


def test_original_locks_are_bounded_and_ordered():
    db = _DB()
    lock_originals(db, (hashlib.sha256(str(i).encode()).hexdigest() for i in range(20000)))
    assert len(db.keys) == LOCK_BUCKETS == len(set(db.keys))
    nums = [int(k.rsplit(":", 1)[1]) for k in db.keys]
    assert nums == sorted(nums)
    one = _DB()
    lock_originals(one, ["ab" * 32, "ab" * 32])
    assert len(one.keys) == 1
