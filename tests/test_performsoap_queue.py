"""Running /performsoap grays out the channel's soap-queue request, but Start SOAP's own label is left alone."""

import soap_automation
from soap_automation import started_by_performsoap


def test_started_by_performsoap(monkeypatch):
    monkeypatch.setattr(soap_automation, "_sent_to_soap_cat", {1: 1000.0, 2: 1000.0})
    monkeypatch.setattr(soap_automation.time, "monotonic", lambda: 1002.0)
    assert not started_by_performsoap(1)  # Start SOAP asked for it
    assert started_by_performsoap(1)  # the next one in that channel wasn't asked for
    assert started_by_performsoap(3)
    monkeypatch.setattr(soap_automation.time, "monotonic", lambda: 2000.0)
    assert started_by_performsoap(2)  # an old request soap-cat never started
