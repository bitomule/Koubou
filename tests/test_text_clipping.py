"""Regression tests for glyphs clipped by the text layer (issue #40)."""

from pathlib import Path

import pytest
from PIL import Image

from koubou.config import (
    ContentItem,
    GradientConfig,
    ScreenshotDefinition,
    TextOverlay,
)
from koubou.generator import ScreenshotGenerator
from koubou.renderers.text import TextRenderer

ARIAL_UNICODE = Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf")

FILLS = {
    "solid": {"color": "#000000"},
    "gradient": {
        "gradient": GradientConfig(type="linear", colors=["#ff0000", "#ff0000"])
    },
    "gradient_stroke": {
        "gradient": GradientConfig(type="linear", colors=["#ff0000", "#ff0000"]),
        "stroke_width": 4,
        "stroke_gradient": GradientConfig(type="linear", colors=["#ff0000", "#ff0000"]),
    },
}


def _render(config: TextOverlay) -> Image.Image:
    canvas = Image.new("RGBA", (1600, 600), (0, 0, 0, 0))
    TextRenderer().render(config, canvas)
    return canvas


def _assert_tails_are_whole(font_family: str, fill: str, **overrides) -> None:
    config = TextOverlay(
        content="jumpy gpq",
        position=(100, 100),
        anchor="top-left",
        alignment="left",
        font_size=112,
        font_family=font_family,
        max_width=1400,
        **FILLS[fill],
        **overrides,
    )
    font = TextRenderer()._get_font(font_family, 112, "normal")
    stroke = config.stroke_width or 0
    expected_bottom = 100 + font.getbbox(config.content, stroke_width=stroke)[3]

    canvas = _render(config)
    visible = canvas.getchannel("A").point(lambda a: 255 if a > 64 else 0)

    assert visible.getbbox()[3] == pytest.approx(expected_bottom, abs=2)


@pytest.mark.skipif(not ARIAL_UNICODE.exists(), reason="Arial Unicode not installed")
@pytest.mark.parametrize("fill", FILLS)
def test_tall_font_keeps_descenders(fill):
    _assert_tails_are_whole(str(ARIAL_UNICODE), fill)


@pytest.mark.parametrize("fill", FILLS)
def test_tight_line_height_keeps_descenders(system_font_file, fill):
    _assert_tails_are_whole(str(system_font_file), fill, line_height=0.8)


def test_gradient_colors_the_descenders(system_font_file):
    canvas = _render(
        TextOverlay(
            content="gggg",
            position=(100, 100),
            anchor="top-left",
            font_size=112,
            font_family=str(system_font_file),
            line_height=0.8,
            **FILLS["gradient"],
        )
    )
    bottom = canvas.getchannel("A").getbbox()[3]
    tail_pixels = [
        pixel
        for x in range(canvas.width)
        if (pixel := canvas.getpixel((x, bottom - 6)))[3] > 200
    ]

    assert tail_pixels
    assert all(pixel[0] > 200 for pixel in tail_pixels)


@pytest.mark.parametrize("line_height, expected", [(None, 1.2), (2.0, 2.0)])
def test_yaml_line_height_reaches_the_renderer(tmp_path, line_height, expected):
    item = {"type": "text", "content": "Hi", "line_height": line_height}
    Image.new("RGBA", (10, 10)).save(tmp_path / "source.png")
    image = {"type": "image", "asset": str(tmp_path / "source.png")}
    screenshot = ScreenshotDefinition(
        content=[ContentItem(**image), ContentItem(**item)]
    )
    generator = ScreenshotGenerator(frame_directory=str(tmp_path))

    config = generator._convert_to_screenshot_config(
        screenshot_def=screenshot,
        device_frame=None,
        default_background=None,
        output_dir=str(tmp_path),
        output_size=(1000, 800),
    )

    assert config.text_overlays[0].line_height == expected


@pytest.mark.parametrize("fill", ["solid", "gradient"])
def test_left_tail_is_whole_without_max_width(system_font_file, fill):
    config = TextOverlay(
        content="jumpy",
        position=(100, 100),
        anchor="top-left",
        font_size=112,
        font_family=str(system_font_file),
        **FILLS[fill],
    )
    font = TextRenderer()._get_font(config.font_family, 112, "normal")
    ink_left = font.getbbox(config.content)[0]

    visible = _render(config).getchannel("A").point(lambda a: 255 if a > 64 else 0)

    assert ink_left < 0
    assert visible.getbbox()[0] == pytest.approx(100 + ink_left, abs=2)
