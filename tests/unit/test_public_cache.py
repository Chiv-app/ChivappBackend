from app.services import public_cache


def test_public_cache_hit_and_invalidation(monkeypatch):
    monkeypatch.setattr(public_cache, "_FORCE_ENABLE", True)
    public_cache.invalidate_public_catalog_cache()

    calls = {"count": 0}

    def compute():
        calls["count"] += 1
        return {"value": calls["count"]}

    first = public_cache.get_or_set_json("test_key", 60, compute)
    second = public_cache.get_or_set_json("test_key", 60, compute)
    assert first == {"value": 1}
    assert second == {"value": 1}
    assert calls["count"] == 1

    public_cache.invalidate_public_catalog_cache()
    third = public_cache.get_or_set_json("test_key", 60, compute)
    assert third == {"value": 2}
    assert calls["count"] == 2
