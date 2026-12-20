from unittest.mock import patch

import app


def test_reply():
    with patch("openai.resources.chat.completions.Completions.create", return_value={"id": "c_1"}) as mock_call:
        out = app.reply("hello")
        assert out["id"] == "c_1"
        mock_call.assert_called_once()
