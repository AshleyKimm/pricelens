"""ClaudeClient / ClaudeExtractor against a fake Anthropic client: no key, no network, no cost.

Checks the parts that are ours: the request we build, how SDK errors become our error types
(which the retry logic in reliability.py depends on), and how bad replies are caught.
"""
from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from pricelens import errors
from pricelens.extract import PROMPT_VERSION, ClaudeClient, ClaudeExtractor
from pricelens.redact import PreparedImage

GOOD = ('{"store_name": "FRESHWAY", "date_raw": "11/18/2026", "date_iso": "2026-11-18", "currency": "USD", '
        '"subtotal": "3.49", "tax_lines": [], "total": "3.49", "legibility": "good", "lines": ['
        '{"raw_text": "MILK 3.49", "description": "MILK", "kind": "item", "section": "items", "quantity": null, '
        '"unit": null, "unit_price": null, "line_total": "3.49", "applies_to_line": null}]}')


def reply(text=GOOD, stop_reason="end_turn", model="claude-opus-5-5", blocks=None, stop_details=None):
    content = blocks if blocks is not None else [NS(type="text", text=text)]
    return NS(content=content, stop_reason=stop_reason, stop_details=stop_details, model=model)


class FakeAnthropic:
    """Stands in for anthropic.Anthropic(): records each request, then returns or raises `result`."""

    def __init__(self, result):
        self.result, self.requests = result, []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def client(result, **kw):
    fake = FakeAnthropic(result)
    return ClaudeClient(client=fake, **kw), fake


def status_error(cls, code, headers=None):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("boom", response=httpx.Response(code, headers=headers or {}, request=req), body=None)


IMG = PreparedImage("abc", b"\xff\xd8fake-jpeg", [], 0)


def test_request_shape():
    c, fake = client(reply(), model="claude-opus-5-5", effort="high")
    text, model = c.generate_json("SYSTEM", [{"type": "text", "text": "hi"}], {"type": "object"})
    assert (text, model) == (GOOD, "claude-opus-5-5")
    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["system"] == "SYSTEM"
    assert req["output_config"] == {"effort": "high", "format": {"type": "json_schema", "schema": {"type": "object"}}}
    assert req["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    assert req["fallbacks"] == "default"


def test_model_that_actually_served_is_reported():
    # After a server-side fallback the reply names a different model; that is what gets stored.
    c, _ = client(reply(model="claude-sonnet-5-5"))
    assert c.generate_json("S", [], {})[1] == "claude-sonnet-5-5"


@pytest.mark.parametrize("cls, code, ours", [
    (anthropic.AuthenticationError, 401, errors.AuthError),
    (anthropic.PermissionDeniedError, 403, errors.AuthError),
    (anthropic.RateLimitError, 429, errors.RateLimitError),
    (anthropic.BadRequestError, 400, errors.PermanentAPIError),
    (anthropic.InternalServerError, 500, errors.TransientAPIError),
    (anthropic.NotFoundError, 404, errors.PermanentAPIError),
])
def test_sdk_errors_become_our_types(cls, code, ours):
    c, _ = client(status_error(cls, code))
    with pytest.raises(ours):
        c.generate_json("S", [], {})


def test_overloaded_529_is_transient():
    c, _ = client(status_error(anthropic.APIStatusError, 529))
    with pytest.raises(errors.TransientAPIError):
        c.generate_json("S", [], {})


def test_rate_limit_passes_on_retry_after():
    c, _ = client(status_error(anthropic.RateLimitError, 429, {"retry-after": "7"}))
    with pytest.raises(errors.RateLimitError) as e:
        c.generate_json("S", [], {})
    assert e.value.retry_after == 7.0


def test_connection_error_is_transient():
    c, _ = client(anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")))
    with pytest.raises(errors.TransientAPIError):
        c.generate_json("S", [], {})


def test_refusal_is_its_own_error():
    c, _ = client(reply(stop_reason="refusal", stop_details=NS(category="cyber")))
    with pytest.raises(errors.RefusalError, match="cyber"):
        c.generate_json("S", [], {})


def test_truncated_reply_is_malformed():
    c, _ = client(reply(stop_reason="max_tokens"))
    with pytest.raises(errors.MalformedOutputError, match="truncated"):
        c.generate_json("S", [], {})


def test_reply_without_text_is_malformed():
    c, _ = client(reply(blocks=[NS(type="thinking", thinking="...")]))
    with pytest.raises(errors.MalformedOutputError, match="no text"):
        c.generate_json("S", [], {})


def test_extractor_sends_image_and_parses_receipt():
    fake = FakeAnthropic(reply())
    result = ClaudeExtractor(client=fake).extract(IMG)
    assert result.receipt.store_name == "FRESHWAY" and result.receipt.lines[0].line_total == "3.49"
    assert result.prompt_version == PROMPT_VERSION and result.raw_json == GOOD
    image, text = fake.requests[0]["messages"][0]["content"]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"
    assert text["type"] == "text"
    schema = fake.requests[0]["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False   # the strict schema from models.py is what gets sent


def test_extractor_rejects_output_that_breaks_the_schema():
    fake = FakeAnthropic(reply(text='{"store_name": "X"}'))
    with pytest.raises(errors.MalformedOutputError):
        ClaudeExtractor(client=fake).extract(IMG)
