"""022-2511 after a SOAP: a console set to Korea gets the NNID fix first, everything else goes to a Soaper."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import soap_automation as sa
import soap_helper as sh


@pytest.fixture
def report(monkeypatch):
    """Enter an error code in the helper's form, with these case notes. Returns (embeds sent, notes)."""
    def _report(code, notes, soap_done=True):
        notes, sent = list(notes), []
        monkeypatch.setattr(sh, "case_notes", lambda channel: notes)
        monkeypatch.setattr(sh, "add_case_note", lambda channel, note: notes.append(note))
        monkeypatch.setattr(sh, "_soap_done", AsyncMock(return_value=soap_done))
        monkeypatch.setattr(sh.records, "record_error_report", lambda *a: None)
        monkeypatch.setattr(sh.records, "in_background", lambda _: None)

        async def send(content=None, embed=None, **_):
            sent.append((content, embed))

        async def run():
            modal = sh.ErrorCodeModal(context="eshop_issue")
            modal.error_code_input = SimpleNamespace(value=code)
            await modal.callback(SimpleNamespace(
                channel=object(), channel_id=1, user=SimpleNamespace(id=5, mention="<@5>"),
                response=SimpleNamespace(send_message=send), followup=SimpleNamespace(send=send),
            ))

        asyncio.run(run())
        return sent, notes

    return _report


KOREA = "Said they changed their console to Korea"


def test_region_answer_writes_the_note_the_helper_looks_for():
    assert f"Said they changed their console to {'Korea'}" == sh.CHANGED_TO_KOREA_NOTE
    assert "Korea" in sa.CHANGED_REGIONS and "Korea" not in sa.USUAL_REGIONS


def test_korean_console_gets_the_nnid_fix_then_a_soaper(report):
    sent, notes = report("022-2511", [KOREA])
    steps = sent[0][1].description
    assert 0 < steps.index("NAND backup") < steps.index("remove your NNID")
    assert sent[0][0] is None  # nobody pinged
    assert sent[1][1].title == "❓ Does the eShop work now?"
    sent, _ = report("022-2511", notes)  # it didn't help
    assert "After Your SOAP" in sent[0][1].title and sent[0][0].startswith("<@&")


def test_other_regions_and_codes_are_unchanged(report):
    sent, _ = report("022-2511", [])
    assert "After Your SOAP" in sent[0][1].title
    sent, _ = report("007-2001", [KOREA])
    assert "After Your SOAP" in sent[0][1].title
    sent, _ = report("022-2511", [KOREA], soap_done=False)
    assert sent[0][1].title == "022-2511 - System Update Required"
