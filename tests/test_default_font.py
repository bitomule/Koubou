"""Default font loading when the system offers few or no fonts."""

import pytest
from PIL import ImageFont

from koubou.exceptions import ConfigurationError
from koubou.renderers.text import TextRenderer

REAL_TRUETYPE = ImageFont.truetype


def only_files(monkeypatch, *available):
    """Resolve only the given font file names, as Pillow does on Linux."""
    requested = []

    def fake_truetype(font=None, size=10, *args, **kwargs):
        if not isinstance(font, str):
            return REAL_TRUETYPE(font, size, *args, **kwargs)
        if font not in available:
            raise OSError("cannot open resource")
        requested.append(font)
        return ImageFont.load_default(size=size)

    monkeypatch.setattr(ImageFont, "truetype", fake_truetype)
    return requested


def test_no_usable_font_fails_instead_of_shrinking_text(monkeypatch):
    only_files(monkeypatch)

    with pytest.raises(ConfigurationError, match="No usable default font"):
        TextRenderer()._get_font("System", 112)


@pytest.mark.parametrize(
    "weight, filename",
    [("normal", "DejaVuSans.ttf"), ("bold", "DejaVuSans-Bold.ttf")],
)
def test_default_font_is_found_by_file_name(monkeypatch, weight, filename):
    requested = only_files(monkeypatch, "DejaVuSans.ttf", "DejaVuSans-Bold.ttf")

    font = TextRenderer()._get_font("System", 112, weight)

    assert requested == [filename]
    assert font.size == 112
