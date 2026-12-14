from presence import status_lines


def test_all_lines():
    lines = status_lines({"soaps": 5525, "nnids": 70, "helpees": 3100, "washing": 1, "week": 42, "soapers": 25})
    assert lines == [
        "🫧 SOAPing 5525 consoles...",
        "🧼 Scrubbing 5525 consoles...",
        "🔄 Transferring 70 NNIDs...",
        "🧹 Assisting 3100 helpees...",
        "🛁 Washing 1 console right now...",
        "✨ 42 sparkling clean consoles this week",
        "🐾 Keeping 25 Soapers company...",
    ]


def test_missing_numbers_leave_their_lines_out():
    assert status_lines({"soaps": 5525, "nnids": 70, "washing": 0}) == [
        "🫧 SOAPing 5525 consoles...",
        "🧼 Scrubbing 5525 consoles...",
        "🔄 Transferring 70 NNIDs...",
    ]
    assert status_lines({}) == ["🧼 Ready to SOAP"]
