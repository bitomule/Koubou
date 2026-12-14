"""Text rendering functionality using Pillow."""

import logging
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ..config import TextOverlay
from ..exceptions import ConfigurationError, TextRenderError
from .gradient import GradientRenderer

logger = logging.getLogger(__name__)


class TextRenderer:
    """Renders text overlays on images."""

    def __init__(self) -> None:
        """Initialize text renderer."""
        self.font_cache: Dict[str, Any] = {}
        self.gradient_renderer = GradientRenderer()

    def render(self, text_config: TextOverlay, canvas: Image.Image) -> None:
        """Render text overlay on the provided canvas.

        Args:
            text_config: Text configuration
            canvas: PIL Image to render text on (modified in place)

        Raises:
            TextRenderError: If rendering fails
        """
        try:
            # Auto-size font if min_font_size and max_height are set
            if (
                text_config.min_font_size is not None
                and text_config.max_width is not None
                and text_config.max_height is not None
            ):
                font_size = self._auto_size_font(
                    text_config.content,
                    text_config.font_family,
                    text_config.font_weight,
                    text_config.font_size,
                    text_config.min_font_size,
                    text_config.max_width,
                    text_config.max_height,
                    text_config.line_height,
                )
                text_config = text_config.model_copy(update={"font_size": font_size})

            # Load font
            font = self._get_font(
                text_config.font_family, text_config.font_size, text_config.font_weight
            )

            # Prepare text with wrapping if needed
            text_lines = self._prepare_text(
                text_config.content,
                font,
                text_config.max_width,
                text_config.max_lines,
                canvas.width,
            )

            # Calculate total text dimensions
            line_height = int(text_config.font_size * text_config.line_height)

            # Calculate anchor-adjusted position
            anchor_x, anchor_y = self._calculate_anchor_position(
                text_config.position,
                text_lines,
                font,
                line_height,
                text_config.anchor,
                text_config.max_width,
                canvas,
                text_config,
            )

            # Calculate the actual text block width (longest line)
            text_block_width = text_config.max_width
            if not text_block_width:
                text_block_width = 0
                for line in text_lines:
                    bbox = font.getbbox(line)
                    line_width = bbox[2] - bbox[0]
                    text_block_width = max(text_block_width, line_width)

            # Calculate text bounds for gradient generation
            total_height = len(text_lines) * line_height
            text_bounds = (anchor_x, anchor_y, text_block_width, total_height)
            ink_bounds = self._measure_ink_bounds(
                text_config, text_lines, font, line_height, text_bounds
            )
            rotation_angle = getattr(text_config, "rotation", 0) or 0
            needs_layer = text_config.box is not None or rotation_angle != 0
            render_canvas = (
                Image.new("RGBA", canvas.size, (0, 0, 0, 0)) if needs_layer else canvas
            )

            if text_config.box:
                self._render_text_boxes(
                    render_canvas,
                    text_config,
                    text_lines,
                    font,
                    line_height,
                    anchor_x,
                    anchor_y,
                    text_block_width,
                )

            # Choose rendering method based on configuration
            if text_config.gradient:
                # Render with gradient
                self._render_gradient_text(
                    render_canvas,
                    text_config,
                    text_lines,
                    font,
                    line_height,
                    anchor_x,
                    anchor_y,
                    text_block_width,
                    ink_bounds,
                )
            else:
                # Render with solid color
                self._render_solid_text(
                    render_canvas,
                    text_config,
                    text_lines,
                    font,
                    line_height,
                    anchor_x,
                    anchor_y,
                    text_block_width,
                    ink_bounds,
                )

            # Apply text rotation if specified (post-processing approach)
            if rotation_angle != 0:
                logger.info(f"🔄 Rotating text by {rotation_angle}°")
                render_canvas = self._rotate_layer_region(
                    render_canvas,
                    self._expand_bounds_for_box(text_bounds, text_config),
                    rotation_angle,
                )

            if needs_layer:
                self._alpha_composite_in_place(canvas, render_canvas)

        except Exception as _e:
            raise TextRenderError(
                f"Failed to render text '{text_config.content[:50]}...': {_e}"
            ) from _e

    def _get_font(
        self, font_family: str, font_size: int, font_weight: str = "normal"
    ) -> ImageFont.ImageFont:
        """Get font with strict loading - no dangerous fallbacks."""
        cache_key = (font_family, font_size, font_weight)

        if cache_key not in self.font_cache:  # type: ignore[comparison-overlap]
            # Use safe default only when no font specified or "System"
            if font_family in ("System", "Arial"):  # Default fonts
                font = self._load_safe_default_font(font_size, font_weight)
            else:
                # User specified font - must load exactly or fail
                try:
                    font = self._load_font_with_weight(
                        font_family, font_size, font_weight
                    )
                except (OSError, IOError) as e:
                    # Provide helpful error message with font installation tips
                    error_msg = (
                        f"Font '{font_family}' not found on this system.\n"
                        f"Options:\n"
                        f"1. Install the font: Copy '{font_family}.ttf' or "
                        f"'{font_family}.otf' to your system fonts directory\n"
                        f"2. Use a system font: 'Arial', 'Helvetica', or 'System'\n"
                        f"3. Check font name spelling and case sensitivity\n"
                        f"System error: {e}"
                    )
                    raise ConfigurationError(error_msg) from e

            self.font_cache[cache_key] = font  # type: ignore[index]

        return self.font_cache[cache_key]  # type: ignore[index]

    def _auto_size_font(
        self,
        text: str,
        font_family: str,
        font_weight: str,
        max_size: int,
        min_size: int,
        max_width: int,
        max_height: int,
        line_height_multiplier: float,
    ) -> int:
        """Find the largest font size where text fits within max_width and max_height.

        Uses binary search over the font size range. At each candidate size, wraps
        text using _prepare_text and checks whether the total block height
        (lines * font_size * line_height) fits within max_height. Total height is
        monotonically non-increasing as font size decreases (smaller glyphs produce
        fewer or equal wrapped lines), so binary search is valid.

        Args:
            text: The text content to measure
            font_family: Font family name
            font_weight: Font weight (normal, bold)
            max_size: Starting/maximum font size
            min_size: Minimum font size floor
            max_width: Maximum width for text wrapping
            max_height: Maximum height in pixels for the text block
            line_height_multiplier: Line height multiplier (e.g. 1.2)

        Returns:
            The resolved font size (always >= min_size)
        """
        low = min_size
        high = max_size
        best = min_size

        best_lines = 0
        best_height = 0

        while low <= high:
            mid = (low + high) // 2
            font = self._get_font(font_family, mid, font_weight)
            lines = self._prepare_text(text, font, max_width, None, None)
            line_height_px = int(mid * line_height_multiplier)
            total_height = len(lines) * line_height_px

            if total_height <= max_height:
                best = mid
                best_lines = len(lines)
                best_height = total_height
                low = mid + 1  # Try larger
            else:
                high = mid - 1  # Too tall, try smaller

        if best < max_size:
            logger.info(
                f"Auto-sized font: {best}px "
                f"({best_lines} lines, {best_height}px / {max_height}px max)"
            )
        else:
            logger.info(f"Auto-sized font: {best}px (fits at max size)")

        return best

    def _load_safe_default_font(
        self, font_size: int, font_weight: str = "normal"
    ) -> ImageFont.ImageFont:
        """Load a safe, high-quality default font."""
        # High-quality system fonts in order of preference
        default_fonts = [
            # macOS system fonts (highest quality)
            ".SF NS Text",
            ".SFNS-Display",
            "San Francisco",
            # Cross-platform high-quality fonts
            "Helvetica Neue",
            "Helvetica",
            "Arial",
            # Linux common fonts (available in most distros and CI)
            "DejaVu Sans",
            "Liberation Sans",
            "Ubuntu",
            "Noto Sans",
            # Fallback system fonts
            "sans-serif",
            # File names: Linux and Windows do not resolve family names
            "arial.ttf",
            "DejaVuSans.ttf",
            "LiberationSans-Regular.ttf",
            "Ubuntu-R.ttf",
            "NotoSans-Regular.ttf",
        ]

        # Try bold variants for bold weight
        if font_weight == "bold":
            bold_fonts = [f"{font} Bold" for font in default_fonts[:7]] + [
                "Helvetica Neue Bold",
                "Helvetica-Bold",
                "Arial Bold",
                "DejaVu Sans Bold",
                "Liberation Sans Bold",
                "Ubuntu Bold",
                "Noto Sans Bold",
                "arialbd.ttf",
                "DejaVuSans-Bold.ttf",
                "LiberationSans-Bold.ttf",
                "Ubuntu-B.ttf",
                "NotoSans-Bold.ttf",
            ]
            default_fonts = bold_fonts + default_fonts

        for font_name in default_fonts:
            try:
                font = ImageFont.truetype(font_name, font_size)
                logger.info(f"Using default font: {font_name}")
                return font  # type: ignore[return-value]
            except (OSError, IOError):
                continue

        raise ConfigurationError(
            f"No usable default font found for size {font_size}.\n"
            "Please install system fonts:\n"
            "- macOS: Arial, Helvetica, or San Francisco (install Xcode or use "
            "Font Book)\n"
            "- Linux: fonts-liberation, fonts-dejavu, or fonts-noto packages\n"
            "- Windows: Arial should be pre-installed"
        )

    def _load_font_with_weight(
        self, font_family: str, font_size: int, font_weight: str
    ) -> ImageFont.ImageFont:
        """Load font with weight support, trying different naming conventions."""
        # Common system fonts with bold variants
        font_variants = {
            "Arial": {
                "normal": ["Arial.ttf", "arial.ttf", "Arial"],
                "bold": ["Arial Bold.ttf", "arial-bold.ttf", "Arial-Bold.ttf", "Arial"],
            },
            "Helvetica": {
                "normal": ["Helvetica.ttc", "helvetica.ttf", "Helvetica"],
                "bold": ["Helvetica-Bold.ttc", "helvetica-bold.ttf", "Helvetica"],
            },
            "System": {
                "normal": [
                    ".SF NS Text",
                    ".SFNS-Display",
                    "San Francisco",
                    "Helvetica Neue",
                ],
                "bold": [
                    ".SF NS Text Bold",
                    ".SFNS-Display Bold",
                    "San Francisco Bold",
                    "Helvetica Neue Bold",
                ],
            },
        }

        # Try to find the appropriate font variant
        variants = font_variants.get(
            font_family, {"normal": [font_family], "bold": [font_family]}
        )
        font_names = variants.get(font_weight, variants.get("normal", [font_family]))

        for font_name in font_names:
            try:
                return ImageFont.truetype(  # type: ignore[return-value]
                    font_name, font_size
                )
            except (OSError, IOError):
                continue

        # If no specific variant found, try the base font name
        try:
            return ImageFont.truetype(  # type: ignore[return-value]
                font_family, font_size
            )
        except (OSError, IOError):
            # Try system font approximation for bold
            if font_weight == "bold":
                try:
                    # On macOS, try to find system fonts
                    for system_font in [".SF NS Text", "Helvetica Neue", "Arial"]:
                        try:
                            return ImageFont.truetype(  # type: ignore[return-value]
                                system_font, font_size
                            )
                        except (OSError, IOError):
                            continue
                except Exception:
                    pass

            raise OSError(
                f"Could not load font {font_family} with weight {font_weight}"
            )

    def _parse_color(self, color_string: str) -> Tuple[int, int, int, int]:
        """Parse hex color string to RGBA tuple."""
        hex_color = color_string.lstrip("#")

        if len(hex_color) == 3:
            # RGB
            r = int(hex_color[0] * 2, 16)
            g = int(hex_color[1] * 2, 16)
            b = int(hex_color[2] * 2, 16)
            a = 255
        elif len(hex_color) == 6:
            # RRGGBB
            r = int(hex_color[0:2], 16)
            g = int(hex_color[2:4], 16)
            b = int(hex_color[4:6], 16)
            a = 255
        elif len(hex_color) == 8:
            # RRGGBBAA
            r = int(hex_color[0:2], 16)
            g = int(hex_color[2:4], 16)
            b = int(hex_color[4:6], 16)
            a = int(hex_color[6:8], 16)
        else:
            raise TextRenderError(f"Invalid color format: {color_string}")

        return (r, g, b, a)

    def _prepare_text(
        self,
        text: str,
        font: ImageFont.ImageFont,
        max_width: Optional[int],
        max_lines: Optional[int] = None,
        canvas_width: Optional[int] = None,
    ) -> list[str]:
        """Prepare text with word wrapping if needed."""
        # If no max_width specified, default to 100% of canvas width
        if not max_width:
            if canvas_width:
                max_width = canvas_width  # 100% of canvas width
            else:
                return [text]  # Fallback: no wrapping if canvas width unknown

        # Use textwrap for basic wrapping, then verify with font metrics
        words = text.split()
        lines = []
        current_line: List[str] = []

        for word in words:
            test_line = " ".join(current_line + [word])

            # Check if this line fits within max_width
            bbox = font.getbbox(test_line)
            text_width = bbox[2] - bbox[0]

            if text_width <= max_width:
                current_line.append(word)
            else:
                # Current line is too long, finish previous line and start new one
                if current_line:
                    lines.append(" ".join(current_line))
                    current_line = [word]
                else:
                    # Single word is too long, add it anyway
                    lines.append(word)

        # Add remaining words
        if current_line:
            lines.append(" ".join(current_line))

        # Apply max_lines limit if specified
        if max_lines and len(lines) > max_lines:
            lines = lines[:max_lines]
            # Add ellipsis to the last line if text was truncated
            if len(lines) == max_lines and lines:
                lines[-1] += "..."

        return lines

    def _calculate_anchor_position(
        self,
        position: Tuple[int, int],
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor: str,
        max_width: Optional[int],
        canvas: Image.Image,
        text_config,
    ) -> Tuple[int, int]:
        """Calculate the anchor-adjusted position for text rendering."""
        x, y = position

        # Calculate text dimensions
        total_height = len(text_lines) * line_height

        # Calculate the widest line to determine text width
        if max_width:
            text_width = max_width
        else:
            text_width = 0
            for line in text_lines:
                bbox = font.getbbox(line)
                line_width = bbox[2] - bbox[0]
                text_width = max(text_width, line_width)

            # Remove auto-scaling - render exactly what user asks for

        # Adjust position based on anchor
        if anchor.endswith("-left"):
            anchor_x = x
        elif anchor.endswith("-center") or anchor == "center":
            anchor_x = x - text_width // 2
        elif anchor.endswith("-right"):
            anchor_x = x - text_width
        else:
            anchor_x = x

        if anchor.startswith("top-"):
            anchor_y = y
        elif anchor.startswith("center-") or anchor == "center":
            anchor_y = y - total_height // 2
        elif anchor.startswith("bottom-"):
            anchor_y = y - total_height
        else:
            anchor_y = y

        return (anchor_x, anchor_y)

    def _measure_ink_bounds(
        self,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        text_bounds: Tuple[int, int, int, int],
    ) -> Tuple[int, int, int, int]:
        """Grow the text block to hold glyphs that reach outside its line boxes."""
        x, y, width, height = text_bounds
        left, top, right, bottom = 0, 0, width, height
        stroke_width = text_config.stroke_width or 0

        for i, line in enumerate(text_lines):
            line_x = self._calculate_line_x(0, line, font, text_config.alignment, width)
            line_y = i * line_height
            bbox = font.getbbox(line, stroke_width=stroke_width)
            left = min(left, line_x + int(bbox[0]))
            top = min(top, line_y + int(bbox[1]))
            right = max(right, line_x + int(bbox[2]))
            bottom = max(bottom, line_y + int(bbox[3]))

        antialias_margin = 2
        if left < 0:
            left -= antialias_margin
        if top < 0:
            top -= antialias_margin
        if right > width:
            right += antialias_margin
        if bottom > height:
            bottom += antialias_margin

        return (x + left, y + top, right - left, bottom - top)

    def _calculate_line_x(
        self,
        base_x: int,
        line: str,
        font: ImageFont.ImageFont,
        alignment: str,
        alignment_width: int,
    ) -> int:
        """Calculate x position for a line based on alignment within the text area."""
        bbox = font.getbbox(line)
        text_width = bbox[2] - bbox[0]

        if alignment == "left":
            return base_x
        elif alignment == "center":
            # Center within the alignment area
            return base_x + (alignment_width - text_width) // 2
        elif alignment == "right":
            # Right align within the alignment area
            return base_x + (alignment_width - text_width)

        return base_x

    def _render_text_boxes(
        self,
        canvas: Image.Image,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
    ) -> None:
        """Render configured text boxes behind the text glyphs."""
        if text_config.box is None:
            return

        draw = ImageDraw.Draw(canvas)
        box_color = self._parse_color(text_config.box.color)
        padding = text_config.box.padding
        radius = self._resolve_box_radius(text_config)

        if text_config.box.level == "paragraph":
            paragraph_bounds = self._calculate_paragraph_box_bounds(
                text_config,
                text_lines,
                font,
                line_height,
                anchor_x,
                anchor_y,
                text_block_width,
                padding,
            )
            self._draw_text_box(draw, paragraph_bounds, radius, box_color)
            return

        self._render_line_fragment_boxes(
            draw,
            text_config,
            text_lines,
            font,
            line_height,
            anchor_x,
            anchor_y,
            text_block_width,
            padding,
            radius,
            box_color,
        )

    def _calculate_paragraph_box_bounds(
        self,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        padding: int,
    ) -> Tuple[int, int, int, int]:
        """Calculate one box around the full wrapped text block."""
        min_x: Optional[int] = None
        min_y: Optional[int] = None
        max_x: Optional[int] = None
        max_y: Optional[int] = None

        for i, line in enumerate(text_lines):
            line_y = anchor_y + i * line_height
            line_x = self._calculate_line_x(
                anchor_x, line, font, text_config.alignment, text_block_width
            )
            line_bounds = self._measure_text_bounds(font, line)
            left = line_x + line_bounds[0]
            top = line_y + line_bounds[1]
            right = line_x + line_bounds[2]
            bottom = line_y + line_bounds[3]

            min_x = left if min_x is None else min(min_x, left)
            min_y = top if min_y is None else min(min_y, top)
            max_x = right if max_x is None else max(max_x, right)
            max_y = bottom if max_y is None else max(max_y, bottom)

        if min_x is None or min_y is None or max_x is None or max_y is None:
            return (anchor_x, anchor_y, anchor_x, anchor_y)

        return (
            min_x - padding,
            min_y - padding,
            max_x + padding,
            max_y + padding,
        )

    def _render_line_fragment_boxes(
        self,
        draw: ImageDraw.ImageDraw,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        padding: int,
        radius: int,
        box_color: Tuple[int, int, int, int],
    ) -> None:
        """Render a box behind each wrapped line fragment."""
        for i, line in enumerate(text_lines):
            if not line.strip():
                continue
            line_y = anchor_y + i * line_height
            line_x = self._calculate_line_x(
                anchor_x, line, font, text_config.alignment, text_block_width
            )
            line_bounds = self._measure_text_bounds(font, line)
            self._draw_text_box(
                draw,
                (
                    line_x + line_bounds[0] - padding,
                    line_y + line_bounds[1] - padding,
                    line_x + line_bounds[2] + padding,
                    line_y + line_bounds[3] + padding,
                ),
                radius,
                box_color,
            )

    def _draw_text_box(
        self,
        draw: ImageDraw.ImageDraw,
        bounds: Tuple[int, int, int, int],
        radius: int,
        fill: Tuple[int, int, int, int],
    ) -> None:
        """Draw a straight or rounded rectangle."""
        if radius > 0:
            draw.rounded_rectangle(bounds, radius=radius, fill=fill)
        else:
            draw.rectangle(bounds, fill=fill)

    def _resolve_box_radius(self, text_config: TextOverlay) -> int:
        """Resolve text box corner radius from configuration defaults."""
        if text_config.box is None:
            return 0
        if text_config.box.type in {"straight", "strait"}:
            return 0
        if text_config.box.corner_radius is not None:
            return text_config.box.corner_radius
        return text_config.box.padding

    def _measure_text_width(self, font: ImageFont.ImageFont, text: str) -> float:
        """Measure text width with kerning-aware metrics when available."""
        if hasattr(font, "getlength"):
            return float(font.getlength(text))
        bbox = font.getbbox(text)
        return float(bbox[2] - bbox[0])

    def _measure_text_bounds(
        self, font: ImageFont.ImageFont, text: str
    ) -> Tuple[int, int, int, int]:
        """Measure text bounds relative to the draw origin."""
        bbox = font.getbbox(text)
        return (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))

    def _expand_bounds_for_box(
        self,
        text_bounds: Tuple[int, int, int, int],
        text_config: TextOverlay,
    ) -> Tuple[int, int, int, int]:
        """Expand text bounds to include box padding and stroke area."""
        x, y, width, height = text_bounds
        padding = 0
        if text_config.box:
            padding = max(padding, text_config.box.padding)
        if text_config.stroke_width:
            padding = max(padding, text_config.stroke_width)
        return (x - padding, y - padding, width + padding * 2, height + padding * 2)

    def _rotate_layer_region(
        self,
        layer: Image.Image,
        bounds: Tuple[int, int, int, int],
        rotation_angle: float,
    ) -> Image.Image:
        """Rotate the rendered text layer around the center of its bounds."""
        x, y, width, height = bounds
        if width <= 0 or height <= 0:
            return layer

        padding = max(width, height) // 4
        crop_bounds = (
            max(0, x - padding),
            max(0, y - padding),
            min(layer.width, x + width + padding),
            min(layer.height, y + height + padding),
        )
        region = layer.crop(crop_bounds)
        rotated = region.rotate(
            -rotation_angle,
            resample=Image.Resampling.BICUBIC,
            expand=True,
        )

        center_x = x + width // 2
        center_y = y + height // 2
        paste_x = center_x - rotated.width // 2
        paste_y = center_y - rotated.height // 2

        rotated_layer = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        rotated_layer.paste(rotated, (paste_x, paste_y), rotated)
        return rotated_layer

    def _alpha_composite_in_place(
        self, canvas: Image.Image, layer: Image.Image
    ) -> None:
        """Alpha composite a full-size layer into canvas in place."""
        composited = Image.alpha_composite(canvas, layer)
        canvas.paste(composited, (0, 0))

    def _render_solid_text(
        self,
        canvas: Image.Image,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        ink_bounds: Tuple[int, int, int, int],
    ) -> None:
        """Render text with solid colors using multi-resolution downsampling
        for quality."""
        # Parse colors
        text_color = self._parse_color(text_config.color or "#000000")
        stroke_color = None
        if text_config.stroke_color:
            stroke_color = self._parse_color(text_config.stroke_color)

        # Use high-resolution rendering for better quality
        self._render_high_res_text(
            canvas,
            text_lines,
            font,
            line_height,
            anchor_x,
            anchor_y,
            text_block_width,
            text_config,
            text_color,
            stroke_color,
            ink_bounds,
        )

    def _render_gradient_text(
        self,
        canvas: Image.Image,
        text_config: TextOverlay,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        ink_bounds: Tuple[int, int, int, int],
    ) -> None:
        """Render text with gradient using high-res mask-based composition."""
        # Use high-resolution rendering for gradient masks too
        text_mask = self._create_high_res_text_mask(
            canvas,
            text_lines,
            font,
            line_height,
            anchor_x,
            anchor_y,
            text_block_width,
            text_config,
            ink_bounds,
        )

        # Generate gradient image for text bounds
        gradient_image = self.gradient_renderer.create_gradient(
            ink_bounds, text_config.gradient  # type: ignore[arg-type]
        )

        # Create full-canvas gradient image
        canvas_gradient = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        canvas_gradient.paste(gradient_image, ink_bounds[:2])

        # Apply mask to show gradient only where text is - use alpha blending
        # for better anti-aliasing
        # Convert mask to alpha channel and apply to gradient for smooth edges
        canvas_gradient.putalpha(text_mask)
        gradient_text = canvas_gradient

        # Handle strokes
        if text_config.stroke_width:
            if text_config.stroke_color:
                # Draw solid stroke first (underneath gradient text)
                stroke_color = self._parse_color(text_config.stroke_color)
                draw = ImageDraw.Draw(canvas)

                for i, line in enumerate(text_lines):
                    current_y = anchor_y + i * line_height
                    line_x = self._calculate_line_x(
                        anchor_x, line, font, text_config.alignment, text_block_width
                    )
                    draw.text(
                        (line_x, current_y),
                        line,
                        font=font,
                        fill=(0, 0, 0, 0),  # Transparent fill
                        stroke_width=text_config.stroke_width,
                        stroke_fill=stroke_color,
                    )
            elif text_config.stroke_gradient:
                # Create separate mask for stroke outline only
                stroke_mask = Image.new("L", canvas.size, 0)
                stroke_draw = ImageDraw.Draw(stroke_mask)

                # Draw stroke outline on mask
                for i, line in enumerate(text_lines):
                    current_y = anchor_y + i * line_height
                    line_x = self._calculate_line_x(
                        anchor_x, line, font, text_config.alignment, text_block_width
                    )

                    # Create stroke-only mask by drawing stroked text and
                    # subtracting filled text
                    stroke_draw.text(
                        (line_x, current_y),
                        line,
                        font=font,
                        fill=128,  # Gray for stroke area
                        stroke_width=text_config.stroke_width,
                        stroke_fill=255,  # White for stroke outline
                    )

                # Generate stroke gradient
                stroke_gradient_image = self.gradient_renderer.create_gradient(
                    ink_bounds, text_config.stroke_gradient
                )

                # Create full-canvas stroke gradient
                canvas_stroke_gradient = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                canvas_stroke_gradient.paste(stroke_gradient_image, ink_bounds[:2])

                # Apply stroke mask using alpha blending
                canvas_stroke_gradient.putalpha(stroke_mask)
                stroke_gradient_text = canvas_stroke_gradient

                # Composite stroke gradient onto canvas first
                canvas.paste(stroke_gradient_text, (0, 0), stroke_gradient_text)

        # Finally, composite gradient text onto canvas
        canvas.paste(gradient_text, (0, 0), gradient_text)

    def _render_high_res_text(
        self,
        canvas: Image.Image,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        text_config: TextOverlay,
        text_color: Tuple[int, int, int, int],
        stroke_color: Optional[Tuple[int, int, int, int]],
        ink_bounds: Tuple[int, int, int, int],
    ) -> None:
        """Render text at 3x resolution and downsample for optimal
        anti-aliasing quality."""
        scale_factor = 3  # Research shows 3x often better than 4x for text quality

        layer_x, layer_y, layer_width, layer_height = ink_bounds

        # Create high-resolution canvas for text region only (optimization)
        hr_width = layer_width * scale_factor
        hr_height = layer_height * scale_factor
        hr_canvas = Image.new("RGBA", (hr_width, hr_height), (0, 0, 0, 0))

        # Create scaled font
        hr_font_size = text_config.font_size * scale_factor
        hr_font = self._get_font(
            text_config.font_family, hr_font_size, text_config.font_weight
        )
        hr_line_height = int(hr_font_size * text_config.line_height)

        # Render text at high resolution
        hr_draw = ImageDraw.Draw(hr_canvas)

        for i, line in enumerate(text_lines):
            # Calculate positions in high-resolution space
            hr_y = (anchor_y - layer_y) * scale_factor + i * hr_line_height

            # Calculate line x position based on alignment
            hr_line_x = self._calculate_line_x(
                (anchor_x - layer_x) * scale_factor,
                line,
                hr_font,
                text_config.alignment,
                text_block_width * scale_factor,
            )

            # Draw text with stroke if specified
            if text_config.stroke_width and stroke_color:
                hr_stroke_width = text_config.stroke_width * scale_factor
                hr_draw.text(
                    (hr_line_x, hr_y),
                    line,
                    font=hr_font,
                    fill=text_color,
                    stroke_width=hr_stroke_width,
                    stroke_fill=stroke_color,
                )
            else:
                hr_draw.text((hr_line_x, hr_y), line, font=hr_font, fill=text_color)

        # Downsample using high-quality resampling
        downsampled_text = hr_canvas.resize(
            (layer_width, layer_height), Image.Resampling.LANCZOS
        )

        # Apply very subtle blur for smoother edges (optional - can be
        # disabled if too soft)
        # Only apply to text edges, not the whole text
        alpha = downsampled_text.split()[-1]  # Get alpha channel
        blurred_alpha = alpha.filter(ImageFilter.GaussianBlur(radius=0.3))

        # Reconstruct text with smoothed alpha
        if downsampled_text.mode == "RGBA":
            r, g, b, _ = downsampled_text.split()
            smoothed_text = Image.merge("RGBA", (r, g, b, blurred_alpha))
        else:
            smoothed_text = downsampled_text

        # Paste the downsampled text onto the original canvas
        canvas.paste(smoothed_text, (layer_x, layer_y), smoothed_text)

    def _create_high_res_text_mask(
        self,
        canvas: Image.Image,
        text_lines: list[str],
        font: ImageFont.ImageFont,
        line_height: int,
        anchor_x: int,
        anchor_y: int,
        text_block_width: int,
        text_config: TextOverlay,
        ink_bounds: Tuple[int, int, int, int],
    ) -> Image.Image:
        """Create high-resolution text mask for gradient rendering with optimal
        anti-aliasing."""
        scale_factor = 3  # Research shows 3x often better than 4x for text quality

        layer_x, layer_y, layer_width, layer_height = ink_bounds

        # Create high-resolution mask for text region only
        hr_width = layer_width * scale_factor
        hr_height = layer_height * scale_factor
        hr_mask = Image.new("L", (hr_width, hr_height), 0)  # Black background

        # Create scaled font
        hr_font_size = text_config.font_size * scale_factor
        hr_font = self._get_font(
            text_config.font_family, hr_font_size, text_config.font_weight
        )
        hr_line_height = int(hr_font_size * text_config.line_height)

        # Render text mask at high resolution
        hr_draw = ImageDraw.Draw(hr_mask)

        for i, line in enumerate(text_lines):
            hr_y = (anchor_y - layer_y) * scale_factor + i * hr_line_height
            hr_line_x = self._calculate_line_x(
                (anchor_x - layer_x) * scale_factor,
                line,
                hr_font,
                text_config.alignment,
                text_block_width * scale_factor,
            )

            # Handle stroke on mask
            if text_config.stroke_width:
                hr_stroke_width = text_config.stroke_width * scale_factor
                if text_config.stroke_gradient:
                    # For gradient stroke, include stroke in main mask
                    hr_draw.text(
                        (hr_line_x, hr_y),
                        line,
                        font=hr_font,
                        fill=255,  # White = show content
                        stroke_width=hr_stroke_width,
                        stroke_fill=255,  # Include stroke in mask
                    )
                else:
                    # For solid stroke, draw stroke separately later
                    hr_draw.text(
                        (hr_line_x, hr_y),
                        line,
                        font=hr_font,
                        fill=255,  # White = show gradient
                        stroke_width=0,  # No stroke in main mask
                    )
            else:
                hr_draw.text((hr_line_x, hr_y), line, font=hr_font, fill=255)

        # Downsample mask using high-quality resampling
        downsampled_mask = hr_mask.resize(
            (layer_width, layer_height), Image.Resampling.LANCZOS
        )

        # Apply very subtle Gaussian blur for smoother edges (research-backed approach)
        # Blur radius of 0.5 is subtle enough to smooth without affecting text sharpness
        smoothed_mask = downsampled_mask.filter(ImageFilter.GaussianBlur(radius=0.5))

        # Create full canvas mask
        full_mask = Image.new("L", canvas.size, 0)
        full_mask.paste(smoothed_mask, (layer_x, layer_y))

        return full_mask

    def _apply_text_rotation(
        self,
        canvas: Image.Image,
        text_config: TextOverlay,
        text_bounds: Tuple[int, int, int, int],
        rotation_angle: float,
    ) -> None:
        """Apply rotation to rendered text using post-processing approach.

        This preserves text quality features (gradients, strokes, anti-aliasing)
        by rotating the final rendered text image.

        Args:
            canvas: Canvas with rendered text (modified in place)
            text_config: Text configuration
            text_bounds: (x, y, width, height) of the text region
            rotation_angle: Rotation angle in degrees (clockwise)
        """
        try:
            anchor_x, anchor_y, text_width, text_height = text_bounds

            # Add padding to prevent edge artifacts during rotation
            padding = max(text_width, text_height) // 4

            # Extract text region with padding
            text_region_bounds = (
                max(0, anchor_x - padding),
                max(0, anchor_y - padding),
                min(canvas.width, anchor_x + text_width + padding),
                min(canvas.height, anchor_y + text_height + padding),
            )

            # Create a larger extraction area to capture the full text
            extract_x1, extract_y1, extract_x2, extract_y2 = text_region_bounds
            extracted_region = canvas.crop(text_region_bounds)

            # Clear the original text area on canvas
            clear_region = Image.new(
                "RGBA", (extract_x2 - extract_x1, extract_y2 - extract_y1), (0, 0, 0, 0)
            )
            canvas.paste(clear_region, (extract_x1, extract_y1))

            # Rotate the extracted text region
            rotated_text = extracted_region.rotate(
                -rotation_angle,  # Negative for clockwise rotation
                resample=Image.Resampling.BICUBIC,  # Use BICUBIC for compatibility
                expand=True,  # Expand bounds to prevent cropping
            )

            # Calculate new center position after rotation
            original_center_x = anchor_x + text_width // 2
            original_center_y = anchor_y + text_height // 2

            # Calculate paste position to center the rotated text at original center
            rotated_width, rotated_height = rotated_text.size
            paste_x = original_center_x - rotated_width // 2
            paste_y = original_center_y - rotated_height // 2

            # Ensure paste position is within canvas bounds
            paste_x = max(0, min(paste_x, canvas.width - rotated_width))
            paste_y = max(0, min(paste_y, canvas.height - rotated_height))

            # Composite rotated text back onto canvas
            # Use alpha compositing to preserve anti-aliasing and transparency
            temp_canvas = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            if (
                paste_x >= 0
                and paste_y >= 0
                and paste_x + rotated_width <= canvas.width
                and paste_y + rotated_height <= canvas.height
            ):
                temp_canvas.paste(rotated_text, (paste_x, paste_y), rotated_text)
                canvas = Image.alpha_composite(canvas, temp_canvas)

                # Copy result back to original canvas (modified in place)
                canvas_array = list(canvas.getdata())
                canvas.putdata(canvas_array)
            else:
                logger.warning(
                    "Rotated text extends beyond canvas bounds, clipping may occur"
                )
                temp_canvas.paste(rotated_text, (paste_x, paste_y), rotated_text)
                canvas = Image.alpha_composite(canvas, temp_canvas)
                canvas_array = list(canvas.getdata())
                canvas.putdata(canvas_array)

        except Exception as e:
            logger.error(f"Text rotation failed: {e}, falling back to non-rotated text")
            # If rotation fails, the original text remains on canvas (fallback behavior)
