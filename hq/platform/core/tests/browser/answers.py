"""A test client's answer as a browser is handed it: its body, carrying the headers it was sent with."""


class Sent(str):
    """A page's body as HQ answered it, carrying the headers it was answered
    with, so the browser runs it under the policy it was sent with."""

    headers: dict[str, str]


def sent(body, headers):
    page = Sent(body)
    page.headers = headers
    return page


class SentFile(bytes):
    """A file HQ answered (a picture a page draws), carrying its headers."""

    headers: dict[str, str]


def answered(response):
    """A test client's answer as the browser is to receive it: its body and
    every header but its length, which Playwright counts from the body."""

    headers = {name: value for name, value in response.items() if name != "Content-Length"}
    if response.get("Content-Type", "").startswith("image/"):
        file = SentFile(response.getvalue())
        file.headers = headers
        return file
    return sent(response.content.decode(), headers)
