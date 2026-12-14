from presence import status_lines


def test_all_lines():
    lines = status_lines({"soaps": 5525, "nnids": 70, "helpees": 3100, "washing": 1, "week": 42, "soapers": 25})
    assert lines == [
        "🫧 SOAPing 𝟓𝟓𝟐𝟓 consoles...",
        "🧼 Scrubbing 𝟓𝟓𝟐𝟓 consoles...",
        "🔄 Transferring 𝟕𝟎 NNIDs...",
        "🧹 Assisting 𝟑𝟏𝟎𝟎 helpees...",
        "🛁 Washing 𝟏 console now...",
        "✨ 𝟒𝟐 sparkling clean consoles this week",
        "🐾 Keeping 𝟐𝟓 Soapers company...",
    ]


def test_missing_numbers_leave_their_lines_out():
    assert status_lines({"soaps": 5525, "nnids": 70, "washing": 0}) == [
        "🫧 SOAPing 𝟓𝟓𝟐𝟓 consoles...",
        "🧼 Scrubbing 𝟓𝟓𝟐𝟓 consoles...",
        "🔄 Transferring 𝟕𝟎 NNIDs...",
    ]
    assert status_lines({}) == ["🧼 Ready to SOAP"]
