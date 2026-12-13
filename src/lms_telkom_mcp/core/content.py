"""Return the selected Moodle content block without page scripts or form values."""

from bs4 import BeautifulSoup

from .client import redact_html_secrets


def content(name, text, node, format):
    result = {} if format == "html" else {name: text}
    if format != "parsed":
        block = BeautifulSoup(str(node) if node else "", "html.parser")
        for child in block.select(
            "script, style, input, textarea, select, button, object, iframe, embed"
        ):
            child.decompose()
        for tag in block.find_all(True):
            for key in list(tag.attrs):
                if key.startswith(("on", "data-")) or key in {"nonce", "srcdoc"}:
                    del tag[key]
        result[name.removesuffix("_text") + "_html"] = redact_html_secrets(str(block))
    return result
