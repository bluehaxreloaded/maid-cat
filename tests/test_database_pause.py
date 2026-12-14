from types import SimpleNamespace

import db
import status


def bot(db_ok):
    cog = SimpleNamespace(db_ok=db_ok)
    return SimpleNamespace(get_cog=lambda name: cog if name == "StatusCog" else None)


def test_database_down(monkeypatch):
    monkeypatch.setattr(db, "enabled", lambda: True)
    monkeypatch.setattr(db, "recently_down", lambda: False)
    assert status.database_down(bot(False))
    assert not status.database_down(bot(True))
    assert not status.database_down(bot(None))  # not checked yet
    monkeypatch.setattr(db, "recently_down", lambda: True)
    assert status.database_down(bot(True))  # a query just failed


def test_no_database_never_pauses(monkeypatch):
    monkeypatch.setattr(db, "enabled", lambda: False)
    assert not status.database_down(bot(False))
