"""Core screenshot generation functionality."""

import io
import json
import logging
import shutil
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from PIL import Image

from .config import (
    GradientConfig,
    LocalizedAsset,
    ProjectConfig,
    ScreenshotConfig,
    TextOverlay,
)
from .exceptions import ConfigurationError, RenderError
from .localization import LocalizedContentResolver, XCStringsManager
from .renderers.background import BackgroundRenderer
from .renderers.device_frame import DeviceFrameRenderer
from .renderers.highlight import HighlightRenderer
from .renderers.html_staging import stage_html_workspace
from .renderers.text import TextRenderer
from .renderers.zoom import ZoomRenderer

logger = logging.getLogger(__name__)


@dataclass
class PreparedHtmlScreenshot:
    """Prepared HTML render inputs for final rendering or live preview."""

    template_path: Path
    variables: Dict[str, str]
    assets: Dict[str, str]
    cleanup_paths: List[Path]

    def cleanup(self) -> None:
        for path in self.cleanup_paths:
            path.unlink(missing_ok=True)


@dataclass
class GenerationTask:
    """Prepared screenshot generation work item."""

    order_index: int
    screenshot_id: str
    language: str
    output_dir: str
    output_size: Tuple[int, int]
    config_dir: Optional[Path]
    device_frame_name: Optional[str]
    screenshot_def: Any
    screenshot_config: Optional[ScreenshotConfig] = None
    base_language: Optional[str] = None
    xcstrings_manager: Optional[Any] = None

    @property
    def is_html(self) -> bool:
        return self.screenshot_config is None


@dataclass
class PreparedHtmlGenerationTask:
    """Prepared HTML task staged on disk for batch rendering."""

    task: GenerationTask
    workspace_dir: Path
    output_path: Path
    layout_path: Path
    cleanup_paths: List[Path]

    def cleanup(self) -> None:
        for path in self.cleanup_paths:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


def resolve_localized_asset(
    asset: Union[str, Dict[str, str]],
    language: str,
    base_language: str,
    config_dir: Optional[Path] = None,
) -> str:
    """Resolve localized asset path using hybrid approach.

    Supports two formats:
    1. String: Convention-based resolution with {lang}/ directory pattern
    2. Dict: Explicit per-language paths with 'default' fallback

    Resolution order:
    - Dict format: explicit mapping[language] → mapping['default'] → ""
    - String format: {lang}/path → {base_lang}/path → direct path

    Args:
        asset: Asset path (string or dict with language mappings)
        language: Current language code (e.g., 'en', 'es')
        base_language: Base/fallback language code
        config_dir: Base directory for resolving relative paths

    Returns:
        Resolved asset path (empty string if not found)

    Examples:
        # Dict format (explicit mapping)
        asset = {
            "en": "path/en.png",
            "es": "path/es.png",
            "default": "path/fallback.png"
        }
        resolve_localized_asset(asset, "en", "en") → "path/en.png"

        # String format (convention-based)
        asset = "screenshots/hero.png"
        # Returns "screenshots/es/hero.png" if exists
        resolve_localized_asset(asset, "es", "en")
        # Returns "screenshots/en/hero.png" if es not found
        resolve_localized_asset(asset, "es", "en")
        # Returns "screenshots/hero.png" if none found
        resolve_localized_asset(asset, "es", "en")
    """
    if not asset:
        return ""

    def language_candidates(*codes: str) -> List[str]:
        candidates: List[str] = []
        for code in codes:
            if not code:
                continue
            normalized = code.strip()
            short = normalized.split("-", 1)[0].split("_", 1)[0]
            for candidate in (normalized, short):
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
        return candidates

    # Case 1: Dict format - Explicit per-language mapping
    if isinstance(asset, dict):
        # Try exact language match, then language-only fallbacks like en-US -> en
        for candidate in language_candidates(language):
            if candidate in asset:
                return asset[candidate]
        # Try default fallback
        if "default" in asset:
            return asset["default"]
        # No match found
        return ""

    # Case 2: String format - Convention-based resolution
    if isinstance(asset, str):
        asset_path = Path(asset)

        # Helper to check if path exists (handles relative/absolute)
        def path_exists(p: Path) -> bool:
            if p.is_absolute():
                return p.exists()
            if config_dir:
                return (config_dir / p).exists()
            return p.exists()

        # Try {lang}/ convention, including language-only fallback en-US -> en
        for candidate in language_candidates(language, base_language):
            localized_path = asset_path.parent / candidate / asset_path.name
            if path_exists(localized_path):
                return str(localized_path)

        # Also support a language directory directly under the asset root:
        # screenshots/iphone/01.png -> screenshots/{lang}/iphone/01.png
        if not asset_path.is_absolute() and len(asset_path.parts) > 2:
            asset_root = Path(asset_path.parts[0])
            asset_rest = Path(*asset_path.parts[1:])
            for candidate in language_candidates(language, base_language):
                localized_path = asset_root / candidate / asset_rest
                if path_exists(localized_path):
                    return str(localized_path)

        # Fallback to direct path
        return asset


def resolve_font_family(font_family: str, config_dir: Optional[Path] = None) -> str:
    """Resolve project-local font paths while preserving system font names."""
    if not font_family or not config_dir:
        return font_family

    font_path = Path(font_family)
    if font_path.is_absolute():
        return font_family

    looks_like_path = (
        "/" in font_family
        or "\\" in font_family
        or font_path.suffix.lower() in {".ttf", ".otf", ".ttc"}
    )
    if not looks_like_path:
        return font_family

    candidate = config_dir / font_path
    if candidate.exists():
        return str(candidate.resolve())

    return font_family


class ScreenshotGenerator:
    """Main class for generating screenshots with backgrounds, text, and frames."""

    def __init__(self, frame_directory: Optional[str] = None):
        """Initialize the screenshot generator.

        Args:
            frame_directory: Path to directory containing device frames.
                           If None, uses bundled frames.
        """
        self.frame_directory = (
            Path(frame_directory)
            if frame_directory
            else self._get_bundled_frames_path()
        )
        self.background_renderer = BackgroundRenderer()
        self.text_renderer = TextRenderer()
        self.device_frame_renderer = DeviceFrameRenderer(self.frame_directory)
        self.highlight_renderer = HighlightRenderer()
        self.zoom_renderer = ZoomRenderer()
        self._html_renderer: Optional[Any] = None

        # Load device frame metadata
        self._load_frame_metadata()

    def _get_bundled_frames_path(self) -> Path:
        """Get path to device frames, downloading if necessary."""
        from .frame_manager import ensure_frames

        return ensure_frames()

    def _load_frame_metadata(self) -> None:
        """Load device frame metadata from JSON files."""
        try:
            frames_json = self.frame_directory / "Frames.json"
            sizes_json = self.frame_directory / "Sizes.json"

            if frames_json.exists():
                with open(frames_json) as f:
                    self.frame_metadata = json.load(f)
            else:
                logger.warning(f"Frames.json not found at {frames_json}")
                self.frame_metadata = {}

            if sizes_json.exists():
                with open(sizes_json) as f:
                    self.size_metadata = json.load(f)
            else:
                logger.warning(f"Sizes.json not found at {sizes_json}")
                self.size_metadata = {}

        except Exception as _e:
            logger.error(f"Failed to load frame metadata: {_e}")
            self.frame_metadata = {}
            self.size_metadata = {}

    def _fit_image_within_canvas(
        self, image: Image.Image, canvas_size: Tuple[int, int]
    ) -> Tuple[Image.Image, float]:
        """Scale an image down so it fully fits within the canvas."""
        image_width, image_height = image.size
        canvas_width, canvas_height = canvas_size

        if image_width <= 0 or image_height <= 0:
            raise RenderError(
                f"Invalid framed asset dimensions: {image_width}×{image_height}"
            )

        fit_scale = min(canvas_width / image_width, canvas_height / image_height, 1.0)
        if fit_scale >= 1.0:
            return image, 1.0

        fitted_width = max(1, int(round(image_width * fit_scale)))
        fitted_height = max(1, int(round(image_height * fit_scale)))

        logger.info(
            f"📱 Auto-fitting framed asset {image_width}×{image_height} into "
            f"canvas {canvas_width}×{canvas_height}: "
            f"scale={fit_scale:.6f}, result={fitted_width}×{fitted_height}"
        )

        return (
            image.resize((fitted_width, fitted_height), Image.Resampling.LANCZOS),
            fit_scale,
        )

    @property
    def html_renderer(self):
        if self._html_renderer is None:
            from .renderers.html_renderer import HtmlRenderer

            self._html_renderer = HtmlRenderer()
        return self._html_renderer

    def _prerender_framed_asset(
        self, asset_path: str, device_frame_name: str
    ) -> Image.Image:
        """Composite a screenshot into a device frame as a single RGBA image."""
        source = Image.open(asset_path).convert("RGBA")
        frame_image = self.device_frame_renderer._load_frame_image(device_frame_name)

        if frame_image.mode != "RGBA":
            frame_image = frame_image.convert("RGBA")

        alpha_channel = frame_image.split()[-1]
        alpha_pixels = alpha_channel.load()
        assert alpha_pixels is not None
        fw, fh = frame_image.size

        # Flood fill from edges to identify outer transparent area
        visited: set[tuple[int, int]] = set()
        queue: deque[tuple[int, int]] = deque()
        for x in range(fw):
            queue.append((x, 0))
            queue.append((x, fh - 1))
        for y in range(fh):
            queue.append((0, y))
            queue.append((fw - 1, y))

        while queue:
            x, y = queue.popleft()
            if (x, y) in visited or x < 0 or x >= fw or y < 0 or y >= fh:
                continue
            pixel_val = alpha_pixels[x, y]
            alpha_val = pixel_val[0] if isinstance(pixel_val, tuple) else pixel_val
            if alpha_val > 0:
                continue
            visited.add((x, y))
            for dx, dy in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
                queue.append((x + dx, y + dy))

        # Find screen area bounding box (transparent pixels NOT in outer area)
        min_x, min_y = fw, fh
        max_x, max_y = 0, 0
        for y in range(fh):
            for x in range(fw):
                pixel_val = alpha_pixels[x, y]
                alpha_val = pixel_val[0] if isinstance(pixel_val, tuple) else pixel_val
                if alpha_val == 0 and (x, y) not in visited:
                    min_x = min(min_x, x)
                    min_y = min(min_y, y)
                    max_x = max(max_x, x)
                    max_y = max(max_y, y)

        screen_w = max_x - min_x + 1
        screen_h = max_y - min_y + 1

        # Fit source image to screen area (maintain aspect ratio)
        src_w, src_h = source.size
        fit_scale = min(screen_w / src_w, screen_h / src_h)
        fitted_w = int(src_w * fit_scale)
        fitted_h = int(src_h * fit_scale)
        fitted = source.resize((fitted_w, fitted_h), Image.Resampling.LANCZOS)

        # Center within screen area
        offset_x = min_x + (screen_w - fitted_w) // 2
        offset_y = min_y + (screen_h - fitted_h) // 2

        # Build composited image: screenshot behind frame, clipped to screen
        result = Image.new("RGBA", frame_image.size, (255, 255, 255, 0))
        result.paste(fitted, (offset_x, offset_y), fitted)

        screen_mask = self.device_frame_renderer.generate_screen_mask_from_image(
            frame_image
        )
        transparent = Image.new("RGBA", frame_image.size, (255, 255, 255, 0))
        result = Image.composite(result, transparent, screen_mask)
        result = Image.alpha_composite(result, frame_image)

        return result

    def _resolve_template_variables(
        self,
        variables: Dict[str, str],
        language: str,
        xcstrings_manager: Optional[Any] = None,
    ) -> Dict[str, str]:
        """Resolve localizable text variables through xcstrings."""
        if not xcstrings_manager:
            return dict(variables)

        resolved = {}
        for key, value in variables.items():
            resolved[key] = xcstrings_manager.get_translation(value, language)
        return resolved

    def _build_assets_map(
        self,
        asset_variables: Dict[str, LocalizedAsset],
        config_dir: Optional[Path],
        language: str = "en",
        base_language: str = "en",
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Build HTML asset mounts and template variables for the sandbox."""
        assets: Dict[str, str] = {}
        template_assets: Dict[str, str] = {}
        for key, value in asset_variables.items():
            resolved = resolve_localized_asset(
                value, language, base_language, config_dir
            )
            if not resolved:
                continue

            candidate = Path(resolved)
            if not candidate.is_absolute() and config_dir:
                candidate = config_dir / candidate

            if candidate.exists():
                mounted_name = key if Path(key).suffix else f"{key}{candidate.suffix}"
                assets[mounted_name] = str(candidate.resolve())
                template_assets[key] = mounted_name
        return assets, template_assets

    def prepare_html_screenshot(
        self,
        screenshot_def: Any,
        config_dir: Optional[Path],
        *,
        device_frame_name: Optional[str] = None,
        language: str = "en",
        base_language: Optional[str] = None,
        xcstrings_manager: Optional[Any] = None,
        assets_output_dir: Optional[Path] = None,
    ) -> PreparedHtmlScreenshot:
        """Prepare resolved variables and staged assets for an HTML screenshot."""
        template_path_str = screenshot_def.template
        if config_dir and not Path(template_path_str).is_absolute():
            template_path = config_dir / template_path_str
        else:
            template_path = Path(template_path_str)

        if not template_path.exists():
            raise ConfigurationError(f"HTML template not found: {template_path}")

        resolved_text = self._resolve_template_variables(
            screenshot_def.variables, language, xcstrings_manager
        )

        resolved_base_language = base_language or language
        assets, resolved_asset_variables = self._build_assets_map(
            screenshot_def.assets,
            config_dir,
            language=language,
            base_language=resolved_base_language,
        )
        should_frame = screenshot_def.frame is not False and device_frame_name
        cleanup_paths: List[Path] = []

        if should_frame:
            assert device_frame_name is not None
            prepared_assets: Dict[str, str] = {}
            for rel_path, abs_path in assets.items():
                if Path(abs_path).suffix.lower() in (".png", ".jpg", ".jpeg"):
                    framed = self._prerender_framed_asset(abs_path, device_frame_name)
                    if assets_output_dir is not None:
                        output_path = assets_output_dir / rel_path
                        output_path.parent.mkdir(parents=True, exist_ok=True)
                        framed.save(output_path, "PNG")
                        prepared_assets[rel_path] = str(output_path.resolve())
                    else:
                        tmp = tempfile.NamedTemporaryFile(
                            suffix=".png", delete=False, prefix="koubou_framed_"
                        )
                        framed.save(tmp.name, "PNG")
                        tmp_path = Path(tmp.name)
                        prepared_assets[rel_path] = str(tmp_path.resolve())
                        cleanup_paths.append(tmp_path)
                else:
                    prepared_assets[rel_path] = abs_path
            assets = prepared_assets

        all_variables = {**resolved_text, **resolved_asset_variables}
        return PreparedHtmlScreenshot(
            template_path=template_path,
            variables=all_variables,
            assets=assets,
            cleanup_paths=cleanup_paths,
        )

    def _resolve_layout_output_path(self, output_path: Path) -> Path:
        """Resolve the sidecar layout JSON path for an HTML screenshot."""
        return output_path.with_suffix(".layout.json")

    def _save_html_render_result(
        self, render_result: Any, output_path: Path, layout_path: Path
    ) -> Path:
        """Persist rendered HTML PNG bytes and sidecar layout JSON."""
        output_path.parent.mkdir(parents=True, exist_ok=True)

        img = Image.open(io.BytesIO(render_result.png_bytes))
        rgb_img = Image.new("RGB", img.size, (255, 255, 255))
        rgb_img.paste(img, mask=img if img.mode == "RGBA" else None)

        if output_path.suffix.lower() == ".jpg":
            rgb_img.save(output_path, "JPEG", quality=95)
        else:
            rgb_img.save(output_path, "PNG")

        layout_path.write_text(
            json.dumps(render_result.layout, separators=(",", ":")),
            encoding="utf-8",
        )

        logger.info(f"Generated HTML screenshot: {output_path}")
        return output_path

    def _prepare_html_generation_task(
        self, task: GenerationTask
    ) -> PreparedHtmlGenerationTask:
        """Stage one HTML task on disk so it can be rendered by the batch renderer."""
        workspace_dir = Path(tempfile.mkdtemp(prefix="koubou_html_batch_"))
        prepared = self.prepare_html_screenshot(
            task.screenshot_def,
            task.config_dir,
            device_frame_name=task.device_frame_name,
            language=task.language,
            base_language=task.base_language,
            xcstrings_manager=task.xcstrings_manager,
            assets_output_dir=workspace_dir,
        )

        try:
            stage_html_workspace(
                template_path=prepared.template_path,
                variables=prepared.variables,
                destination_dir=workspace_dir,
                assets=prepared.assets,
            )
        except Exception:
            prepared.cleanup()
            shutil.rmtree(workspace_dir, ignore_errors=True)
            raise

        output_path = self._resolve_output_path(
            task.output_dir, task.screenshot_id, task.config_dir
        )
        layout_path = self._resolve_layout_output_path(output_path)
        cleanup_paths = list(prepared.cleanup_paths)
        cleanup_paths.append(workspace_dir)
        return PreparedHtmlGenerationTask(
            task=task,
            workspace_dir=workspace_dir,
            output_path=output_path,
            layout_path=layout_path,
            cleanup_paths=cleanup_paths,
        )

    def _execute_html_generation_tasks(
        self, tasks: List[GenerationTask], parallel_workers: int
    ) -> Dict[int, Path]:
        """Render HTML tasks with a shared browser and isolated contexts."""
        if not tasks:
            return {}

        from .renderers.html_renderer import HtmlBatchRenderTask, HtmlRenderer

        prepared_tasks: List[PreparedHtmlGenerationTask] = []
        try:
            for task in tasks:
                prepared_tasks.append(self._prepare_html_generation_task(task))

            render_tasks = [
                HtmlBatchRenderTask(
                    workspace_dir=prepared_task.workspace_dir,
                    size=prepared_task.task.output_size,
                )
                for prepared_task in prepared_tasks
            ]
            outcomes = HtmlRenderer.render_staged_batch_with_layout(
                render_tasks, max_concurrency=parallel_workers
            )

            completed: Dict[int, Path] = {}
            for prepared_task, outcome in zip(prepared_tasks, outcomes):
                if outcome.error is not None:
                    logger.error(
                        f"Failed to generate {prepared_task.task.screenshot_id} for "
                        f"{prepared_task.task.device_frame_name}/"
                        f"{prepared_task.task.language}: {outcome.error}"
                    )
                    continue
                assert outcome.result is not None
                completed[prepared_task.task.order_index] = (
                    self._save_html_render_result(
                        outcome.result,
                        prepared_task.output_path,
                        prepared_task.layout_path,
                    )
                )

            return completed
        finally:
            for prepared_task in prepared_tasks:
                prepared_task.cleanup()

    def _generate_html_screenshot(
        self,
        screenshot_def: Any,
        screenshot_id: str,
        output_dir: str,
        output_size: Tuple[int, int],
        config_dir: Optional[Path],
        device_frame_name: Optional[str] = None,
        language: str = "en",
        base_language: Optional[str] = None,
        xcstrings_manager: Optional[Any] = None,
    ) -> Path:
        """Generate a screenshot from an HTML template."""
        prepared = self.prepare_html_screenshot(
            screenshot_def,
            config_dir,
            device_frame_name=device_frame_name,
            language=language,
            base_language=base_language,
            xcstrings_manager=xcstrings_manager,
        )

        try:
            with tempfile.TemporaryDirectory(prefix="koubou_html_") as workspace:
                workspace_dir = Path(workspace)
                stage_html_workspace(
                    template_path=prepared.template_path,
                    variables=prepared.variables,
                    destination_dir=workspace_dir,
                    assets=prepared.assets,
                )
                render_result = self.html_renderer.render_staged_with_layout(
                    workspace_dir, output_size
                )
        finally:
            prepared.cleanup()

        output_path = self._resolve_output_path(output_dir, screenshot_id, config_dir)
        layout_path = self._resolve_layout_output_path(output_path)
        return self._save_html_render_result(render_result, output_path, layout_path)

    def generate_screenshot(self, config: ScreenshotConfig) -> Path:
        """Generate a single screenshot based on configuration.

        Args:
            config: Screenshot configuration

        Returns:
            Path to generated screenshot

        Raises:
            RenderError: If generation fails
        """
        try:
            logger.info(f"🎬 Starting generation: {config.name}")

            # Create canvas at target size
            # output_size is validated to tuple by Pydantic
            canvas = Image.new(
                "RGBA", config.output_size, (255, 255, 255, 0)  # type: ignore[arg-type]
            )
            logger.info(f"🎨 Created canvas: {config.output_size}")

            # Render background if specified
            if config.background:
                logger.info(f"🌈 Rendering background: {config.background.type}")
                self.background_renderer.render(config.background, canvas)

            # Process multiple images if available, otherwise use single image
            # (backward compatibility)
            if hasattr(config, "_image_configs") and config._image_configs:
                logger.info(
                    f"📷 Processing {len(config._image_configs)} images in layer order"
                )
                # Process images in YAML order (first = bottom layer, last = top layer)
                for i, img_config in enumerate(config._image_configs):
                    logger.info(
                        f"📐 Layer {i+1}/{len(config._image_configs)}: "
                        f"{Path(img_config['path']).name}"
                    )

                    # Load and position each image
                    source_image = self._load_source_image(img_config["path"])
                    logger.info(f"📷 Loaded source: {source_image.size}")

                    # Create temporary config for this image
                    temp_config = self._create_temp_config_for_image(config, img_config)

                    # Apply device frame if specified for this image
                    if img_config["frame"] and config.device_frame:
                        logger.info(
                            f"📱 Applying device frame to asset: {config.device_frame}"
                        )
                        positioned_image = self._apply_asset_frame(
                            source_image, canvas, temp_config
                        )
                    else:
                        positioned_image = self._position_source_image(
                            source_image, canvas, temp_config
                        )

                    # Composite this layer onto canvas
                    canvas = Image.alpha_composite(canvas, positioned_image)
            else:
                # Backward compatibility: single image processing
                logger.info("📷 Processing single image (legacy mode)")
                source_image = self._load_source_image(config.source_image)
                logger.info(f"📷 Loaded source: {source_image.size}")

                # Apply device frame to individual image if frame: true
                if config.image_frame and config.device_frame:
                    logger.info(
                        f"📱 Applying device frame to asset: {config.device_frame}"
                    )
                    positioned_image = self._apply_asset_frame(
                        source_image, canvas, config
                    )
                else:
                    logger.info("📐 Positioning source image")
                    positioned_image = self._position_source_image(
                        source_image, canvas, config
                    )

                canvas = Image.alpha_composite(canvas, positioned_image)

            # Render highlights (after images, before text)
            if hasattr(config, "_highlight_configs") and config._highlight_configs:
                logger.info(f"🔦 Rendering {len(config._highlight_configs)} highlights")
                for hl_config in config._highlight_configs:
                    self.highlight_renderer.render(hl_config, canvas)

            # Render zoom callouts (after highlights, before text)
            if hasattr(config, "_zoom_configs") and config._zoom_configs:
                logger.info(f"🔍 Rendering {len(config._zoom_configs)} zoom callouts")
                for zm_config in config._zoom_configs:
                    self.zoom_renderer.render(zm_config, canvas)

            # Render text overlays
            if config.text_overlays:
                logger.info(f"✏️  Rendering {len(config.text_overlays)} text overlays")
                for overlay in config.text_overlays:
                    self.text_renderer.render(overlay, canvas)

            # Save final image
            output_path = self._get_output_path(config)
            logger.info(f"💾 Saving to: {output_path}")

            # Ensure output directory exists
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Save based on file extension
            if output_path.suffix.lower() == ".jpg":
                rgb_canvas = self._flatten_to_rgb(canvas)
                rgb_canvas.save(output_path, "JPEG", quality=95)
            elif self._should_preserve_alpha(config.background):
                canvas.save(output_path, "PNG")
            else:
                # App Store screenshots should not include alpha unless the
                # background explicitly requests transparency.
                rgb_canvas = self._flatten_to_rgb(canvas)
                rgb_canvas.save(output_path, "PNG")

            logger.info(f"✅ Generated: {config.name}")
            return output_path

        except Exception as _e:
            logger.error(f"❌ Generation failed for {config.name}: {_e}")
            raise RenderError(
                f"Failed to generate screenshot '{config.name}': {_e}"
            ) from _e

    def _flatten_to_rgb(self, image: Image.Image) -> Image.Image:
        """Composite an RGBA image over white and return RGB output."""
        rgb_image = Image.new("RGB", image.size, (255, 255, 255))
        rgb_image.paste(image, mask=image if image.mode == "RGBA" else None)
        return rgb_image

    def _should_preserve_alpha(self, background: Optional[GradientConfig]) -> bool:
        """Return whether PNG output should keep transparency."""
        if background is None:
            return False
        if background.type == "transparent":
            return True
        for color in background.colors:
            hex_color = color.lstrip("#")
            if len(hex_color) == 8 and int(hex_color[6:8], 16) < 255:
                return True
        return False

    def _load_source_image(self, image_path: str) -> Image.Image:
        """Load and validate source image."""
        try:
            opened_image = Image.open(image_path)
            # Convert to RGBA to ensure consistent handling
            if opened_image.mode != "RGBA":
                return opened_image.convert("RGBA")
            return opened_image
        except Exception as _e:
            raise RenderError(
                f"Failed to load source image '{image_path}': {_e}"
            ) from _e

    def _position_source_image(
        self, source_image: Image.Image, canvas: Image.Image, config: ScreenshotConfig
    ) -> Image.Image:
        """Position source image on canvas using scale and % coordinates."""
        canvas_width, canvas_height = canvas.size

        # Apply scale factor from config
        scale_factor = config.image_scale or 1.0
        original_width, original_height = source_image.size
        scaled_width = int(original_width * scale_factor)
        scaled_height = int(original_height * scale_factor)

        logger.info(
            f"📏 Scaling image: {original_width}×{original_height} → "
            f"{scaled_width}×{scaled_height} (scale: {scale_factor})"
        )

        # Resize the source image
        if scale_factor != 1.0:
            source_image = source_image.resize(
                (scaled_width, scaled_height), Image.Resampling.LANCZOS
            )

        # Apply rotation if specified
        rotation_angle = getattr(config, "image_rotation", 0) or 0
        if rotation_angle != 0:
            logger.info(f"🔄 Rotating image by {rotation_angle}°")
            source_image = source_image.rotate(
                -rotation_angle,  # Negative for clockwise rotation
                resample=Image.Resampling.BICUBIC,  # Use BICUBIC for compatibility
                expand=True,  # Expand bounds to prevent cropping
            )
            # Update dimensions after rotation
            scaled_width, scaled_height = source_image.size

        # Position image at % coordinates relative to canvas
        position = config.image_position or ["50%", "50%"]
        x_percent, y_percent = position

        # Resolve requested position, then apply horizontal alignment semantics
        requested_x = self._convert_percentage_to_pixels(x_percent, canvas_width)
        center_y = self._convert_percentage_to_pixels(y_percent, canvas_height)
        alignment = getattr(config, "image_alignment", "center") or "center"

        x = self._calculate_horizontal_position(requested_x, scaled_width, alignment)
        y = center_y - scaled_height // 2

        logger.info(
            f"📐 Positioning asset: requested={position}, alignment={alignment} → "
            f"top-left at ({x}, {y})"
        )

        # Create positioned image
        positioned = Image.new("RGBA", canvas.size, (255, 255, 255, 0))
        positioned.paste(source_image, (x, y), source_image)

        return positioned

    def _create_temp_config_for_image(
        self, base_config: ScreenshotConfig, img_config: dict
    ) -> Any:
        """Create a temporary config for individual image processing."""

        # Create a copy of the base config with image-specific settings
        class TempConfig:
            def __init__(self, base: ScreenshotConfig, img: dict) -> None:
                self.name = base.name
                self.device_frame = base.device_frame
                self.output_size = base.output_size
                self.image_position = img["position"]
                self.image_alignment = img.get("alignment", "center")
                self.image_scale = img["scale"]
                self.image_frame = img["frame"]
                self.image_rotation = img.get("rotation", 0)

        return TempConfig(base_config, img_config)

    def _parse_position_value(self, value: str, dimension: int) -> int:
        """Parse percentage, pixel-suffixed, or raw numeric position value."""
        normalized = value.strip().lower()
        if normalized.endswith("%"):
            percentage = float(normalized[:-1])
            return int(dimension * percentage / 100.0)
        if normalized.endswith("px"):
            normalized = normalized[:-2].strip()
        return int(float(normalized))

    def _convert_percentage_to_pixels(self, percentage_str: str, dimension: int) -> int:
        """Convert percentage or pixel value string to pixel position."""
        return self._parse_position_value(percentage_str, dimension)

    def _apply_device_frame_overlay(
        self, canvas: Image.Image, device_frame_name: str
    ) -> Image.Image:
        """Apply device frame as an overlay on the canvas."""
        try:
            # Load device frame image
            frame_image = self.device_frame_renderer._load_frame_image(
                device_frame_name
            )
            logger.info(f"📱 Loaded frame overlay: {frame_image.size}")

            # The canvas should already be sized to match the frame
            # Simply composite the frame over the canvas
            if frame_image.size == canvas.size:
                # Perfect match - direct composite
                return Image.alpha_composite(canvas, frame_image)
            else:
                # Size mismatch - need to handle this case
                logger.warning(
                    f"Canvas size {canvas.size} doesn't match frame size "
                    f"{frame_image.size}"
                )
                # For now, resize canvas to match frame
                resized_canvas = canvas.resize(
                    frame_image.size, Image.Resampling.LANCZOS
                )
                return Image.alpha_composite(resized_canvas, frame_image)

        except Exception as _e:
            logger.error(f"Failed to apply device frame overlay: {_e}")
            return canvas  # Return original canvas if frame fails

    def _apply_asset_frame(
        self,
        source_image: Image.Image,
        canvas: Image.Image,
        config: ScreenshotConfig,
    ) -> Image.Image:
        """Apply device frame to individual asset with proper screen fitting.

        This function:
        1. Loads frame and detects screen area from alpha channel
        2. Fits source image to detected screen bounds (maintaining aspect ratio)
        3. Scales both fitted source and frame by image_scale
        4. Positions them together at specified location
        5. Applies mask to preserve rounded corners
        6. Overlays frame on top
        """
        try:
            # Load frame
            if config.device_frame is None:
                raise RenderError("Device frame name is required")
            frame_image = self.device_frame_renderer._load_frame_image(
                config.device_frame
            )
            original_frame_size = frame_image.size
            logger.info(f"📱 Original frame size: {original_frame_size}")

            # Detect screen bounds using flood fill from frame edges
            # Frame structure:
            # outer area (alpha=0) -> bezel (alpha>0) -> screen (alpha=0)
            # We need to exclude the outer area to find just the screen
            if frame_image.mode != "RGBA":
                frame_image = frame_image.convert("RGBA")

            alpha_channel = frame_image.split()[-1]
            alpha_pixels = alpha_channel.load()
            frame_width, frame_height = frame_image.size

            if alpha_pixels is None:
                raise RenderError("Failed to load alpha pixel data from frame")

            # Flood fill from edges to mark outer transparent area
            from collections import deque

            visited: set[tuple[int, int]] = set()
            queue: deque[tuple[int, int]] = deque()

            # Start from all edge pixels
            for x in range(frame_width):
                queue.append((x, 0))
                queue.append((x, frame_height - 1))
            for y in range(frame_height):
                queue.append((0, y))
                queue.append((frame_width - 1, y))

            # Flood fill to find outer area
            while queue:
                x, y = queue.popleft()
                if (
                    (x, y) in visited
                    or x < 0
                    or x >= frame_width
                    or y < 0
                    or y >= frame_height
                ):
                    continue
                pixel_val = alpha_pixels[x, y]
                alpha_val = pixel_val[0] if isinstance(pixel_val, tuple) else pixel_val
                if alpha_val > 0:  # Hit bezel, stop
                    continue
                visited.add((x, y))
                for dx, dy in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
                    queue.append((x + dx, y + dy))

            # Find bounding box of screen area (alpha=0 but NOT in visited)
            min_x, min_y = frame_width, frame_height
            max_x, max_y = 0, 0

            for y in range(frame_height):
                for x in range(frame_width):
                    pixel_val = alpha_pixels[x, y]
                    alpha_val = (
                        pixel_val[0] if isinstance(pixel_val, tuple) else pixel_val
                    )
                    if alpha_val == 0 and (x, y) not in visited:  # Pure screen area
                        min_x = min(min_x, x)
                        min_y = min(min_y, y)
                        max_x = max(max_x, x)
                        max_y = max(max_y, y)

            # Don't expand - use exact detected screen bounds
            # The mask will handle edge gradients via anti-aliasing
            screen_x = min_x
            screen_y = min_y
            screen_width = max_x - min_x + 1
            screen_height = max_y - min_y + 1

            logger.info(
                f"📱 Detected screen area from flood fill: ({screen_x}, {screen_y}) "
                f"{screen_width}×{screen_height}"
            )

            # Step 1: Fit source image to frame's screen area
            source_width, source_height = source_image.size

            # Validate source dimensions to prevent division by zero
            if source_width <= 0 or source_height <= 0:
                raise ValueError(
                    f"Invalid source image dimensions: {source_width}×{source_height}"
                )

            scale_x = screen_width / source_width
            scale_y = screen_height / source_height
            fit_scale = min(scale_x, scale_y)  # Maintain aspect ratio

            fitted_width = int(source_width * fit_scale)
            fitted_height = int(source_height * fit_scale)

            logger.info(
                f"📱 Fitting source {source_width}×{source_height} to screen area "
                f"{screen_width}×{screen_height}: "
                f"scale={fit_scale:.3f}, result={fitted_width}×{fitted_height}"
            )

            fitted_source = source_image.resize(
                (fitted_width, fitted_height), Image.Resampling.LANCZOS
            )

            # Step 2: Apply image_scale to both fitted source and frame
            asset_scale = config.image_scale or 1.0

            final_source_width = int(fitted_width * asset_scale)
            final_source_height = int(fitted_height * asset_scale)
            final_source = fitted_source.resize(
                (final_source_width, final_source_height), Image.Resampling.LANCZOS
            )

            scaled_frame_width = int(original_frame_size[0] * asset_scale)
            scaled_frame_height = int(original_frame_size[1] * asset_scale)
            scaled_frame = frame_image.resize(
                (scaled_frame_width, scaled_frame_height), Image.Resampling.LANCZOS
            )

            logger.info(
                f"📱 Applied scale {asset_scale}: "
                f"source {fitted_width}×{fitted_height} → "
                f"{final_source_width}×{final_source_height}, "
                f"frame → {scaled_frame_width}×{scaled_frame_height}"
            )

            # Step 3: Generate screen mask from scaled frame (preserves rounded corners)
            screen_mask = self.device_frame_renderer.generate_screen_mask_from_image(
                scaled_frame
            )

            # Step 4: Calculate positioning
            position = config.image_position or ["50%", "50%"]
            requested_x = self._convert_percentage_to_pixels(position[0], canvas.width)
            center_y = self._convert_percentage_to_pixels(position[1], canvas.height)
            alignment = getattr(config, "image_alignment", "center") or "center"

            # Source position (centered within frame's screen area)
            scaled_screen_x = int(screen_x * asset_scale)
            scaled_screen_y = int(screen_y * asset_scale)
            scaled_screen_width = int(screen_width * asset_scale)
            scaled_screen_height = int(screen_height * asset_scale)

            # Center source within scaled screen area
            source_offset_x = (scaled_screen_width - final_source_width) // 2
            source_offset_y = (scaled_screen_height - final_source_height) // 2

            source_local_x = scaled_screen_x + source_offset_x
            source_local_y = scaled_screen_y + source_offset_y

            # Step 5: Build framed asset in frame-local coordinates
            framed_asset = Image.new(
                "RGBA", (scaled_frame_width, scaled_frame_height), (255, 255, 255, 0)
            )
            framed_asset.paste(
                final_source, (source_local_x, source_local_y), final_source
            )

            # Clip source to the screen area with anti-aliased mask
            transparent_frame_bg = Image.new(
                "RGBA", (scaled_frame_width, scaled_frame_height), (255, 255, 255, 0)
            )
            framed_asset = Image.composite(
                framed_asset, transparent_frame_bg, screen_mask
            )

            # Overlay frame bezel on top of clipped source
            framed_asset = Image.alpha_composite(framed_asset, scaled_frame)

            # Step 6: Apply optional rotation to the whole framed asset
            rotation_angle = getattr(config, "image_rotation", 0) or 0
            if rotation_angle != 0:
                logger.info(f"🔄 Rotating framed asset by {rotation_angle}°")
                framed_asset = framed_asset.rotate(
                    -rotation_angle,  # Negative for clockwise rotation
                    resample=Image.Resampling.BICUBIC,
                    expand=True,
                )

            framed_asset, canvas_fit_scale = self._fit_image_within_canvas(
                framed_asset, canvas.size
            )
            if canvas_fit_scale < 1.0:
                logger.info(
                    f"📱 Reduced framed asset scale from {asset_scale:.3f} "
                    f"to {asset_scale * canvas_fit_scale:.6f} to avoid clipping"
                )

            # Step 7: Place framed asset on canvas using horizontal alignment
            framed_width, framed_height = framed_asset.size
            frame_x = self._calculate_horizontal_position(
                requested_x, framed_width, alignment
            )
            frame_y = center_y - framed_height // 2

            logger.info(
                f"📱 Positioning framed asset: requested={position}, "
                f"alignment={alignment}, top-left at ({frame_x}, {frame_y})"
            )

            result = Image.new("RGBA", canvas.size, (255, 255, 255, 0))
            result.paste(framed_asset, (frame_x, frame_y), framed_asset)

            logger.info(
                "📱 Applied device frame with proper fitting, masking, and rotation"
            )
            return result

        except Exception as e:
            logger.error(f"Failed to apply asset frame: {e}")
            raise ConfigurationError(
                f"Frame application failed for '{config.device_frame}': {e}. "
                f"Verify the device frame exists and is properly configured."
            ) from e

    def _get_output_path(self, config: ScreenshotConfig) -> Path:
        """Determine output path for generated screenshot."""
        if config.output_path:
            return Path(config.output_path)

        # Generate default path
        safe_name = "".join(
            c for c in config.name if c.isalnum() or c in (" ", "-", "_")
        ).rstrip()
        safe_name = safe_name.replace(" ", "_").lower()
        return Path("output") / f"{safe_name}.png"

    def generate_project(
        self, project_config: ProjectConfig, config_dir: Optional[Path] = None
    ) -> List[Path]:
        """Generate all screenshots in a project configuration.

        Args:
            project_config: Complete project configuration
            config_dir: Directory containing the config file (for relative path
                resolution)

        Returns:
            List of paths to generated screenshots
        """
        logger.info(f"🚀 Starting project: {project_config.project.name}")
        logger.info(f"📁 Output directory: {project_config.project.output_dir}")
        logger.info(f"🎯 Screenshots to generate: {len(project_config.screenshots)}")

        # Use unified generation approach (handles both single and multi-language)
        return self._generate_localized_project(project_config, config_dir)

    @staticmethod
    def _all_screenshot_variants(project_config: ProjectConfig) -> List[Any]:
        return [
            screenshot_def
            for display in project_config.project.resolved_displays()
            for screenshot_def in project_config.screenshots_for_display(
                display.name
            ).values()
        ]

    def _build_generation_tasks(
        self,
        project_config: ProjectConfig,
        *,
        config_dir: Path,
        localization_config: Optional[Any],
        xcstrings_manager: Optional[Any],
        content_resolver: Optional[Any],
        default_background: Optional[GradientConfig],
        device: str,
        output_size: Tuple[int, int],
        languages: List[str],
        screenshots: Optional[Dict[str, Any]] = None,
    ) -> List[GenerationTask]:
        """Build ordered generation tasks for a project."""
        from copy import deepcopy

        if screenshots is None:
            screenshots = project_config.screenshots

        tasks: List[GenerationTask] = []
        for language in languages:
            logger.info(
                f"🌐 Generating screenshots for device: {device}, "
                f"language: {language}"
            )

            for i, (screenshot_id, screenshot_def) in enumerate(screenshots.items(), 1):
                logger.info(
                    f"[{device}] [{language}] "
                    f"[{i}/{len(screenshots)}] {screenshot_id}"
                )

                if localization_config:
                    device_output_dir = str(
                        Path(project_config.project.output_dir)
                        / language
                        / device.replace(" ", "_")
                    )
                else:
                    device_output_dir = str(
                        Path(project_config.project.output_dir)
                        / device.replace(" ", "_")
                    )

                base_language = (
                    localization_config.base_language if localization_config else None
                )

                if screenshot_def.template:
                    tasks.append(
                        GenerationTask(
                            order_index=len(tasks),
                            screenshot_id=screenshot_id,
                            language=language,
                            output_dir=device_output_dir,
                            output_size=output_size,
                            config_dir=config_dir,
                            device_frame_name=device,
                            screenshot_def=screenshot_def,
                            base_language=base_language,
                            xcstrings_manager=xcstrings_manager,
                        )
                    )
                    continue

                if localization_config and screenshot_def.content:
                    assert content_resolver is not None
                    localized_content = content_resolver.localize_content_items(
                        screenshot_def.content, language
                    )
                    processed_screenshot_def = deepcopy(screenshot_def)
                    processed_screenshot_def.content = localized_content
                else:
                    processed_screenshot_def = screenshot_def

                temp_config = self._convert_to_screenshot_config(
                    processed_screenshot_def,
                    device,
                    default_background,
                    device_output_dir,
                    config_dir,
                    screenshot_id,
                    output_size=output_size,
                    language=language,
                    base_language=base_language,
                )
                if not temp_config:
                    logger.warning(
                        f"Skipping {screenshot_id} for {device}/{language}: "
                        f"no source image found"
                    )
                    continue

                tasks.append(
                    GenerationTask(
                        order_index=len(tasks),
                        screenshot_id=screenshot_id,
                        language=language,
                        output_dir=device_output_dir,
                        output_size=output_size,
                        config_dir=config_dir,
                        device_frame_name=device,
                        screenshot_def=processed_screenshot_def,
                        screenshot_config=temp_config,
                        base_language=base_language,
                    )
                )

        return tasks

    def _run_generation_task(
        self, task: GenerationTask, generator: Optional["ScreenshotGenerator"] = None
    ) -> Path:
        """Execute a prepared generation task."""
        task_generator = generator or ScreenshotGenerator(
            frame_directory=str(self.frame_directory)
        )

        try:
            if task.is_html:
                return task_generator._generate_html_screenshot(
                    screenshot_def=task.screenshot_def,
                    screenshot_id=task.screenshot_id,
                    output_dir=task.output_dir,
                    output_size=task.output_size,
                    config_dir=task.config_dir,
                    device_frame_name=task.device_frame_name,
                    language=task.language,
                    base_language=task.base_language,
                    xcstrings_manager=task.xcstrings_manager,
                )

            assert task.screenshot_config is not None
            return task_generator.generate_screenshot(task.screenshot_config)
        finally:
            if generator is None and task_generator._html_renderer:
                task_generator._html_renderer.close()
                task_generator._html_renderer = None

    def _execute_generation_tasks(
        self, tasks: List[GenerationTask], parallel_workers: int
    ) -> List[Path]:
        """Run generation tasks sequentially or in parallel while preserving order."""
        if not tasks:
            return []

        worker_count = max(1, min(parallel_workers, len(tasks)))
        if worker_count == 1:
            results: List[Path] = []
            for task in tasks:
                try:
                    results.append(self._run_generation_task(task, generator=self))
                except Exception as _e:
                    logger.error(
                        f"Failed to generate {task.screenshot_id} for "
                        f"{task.device_frame_name}/{task.language}: {_e}"
                    )
            return results

        html_tasks = [task for task in tasks if task.is_html]
        content_tasks = [task for task in tasks if not task.is_html]

        logger.info(
            f"⚡ Parallel rendering enabled with {worker_count} workers "
            f"for {len(tasks)} screenshot task(s)"
        )
        if html_tasks:
            logger.info(
                "🌐 HTML screenshots will render with a shared browser and "
                "isolated contexts"
            )

        completed: Dict[int, Path] = {}
        if content_tasks:
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                future_to_task = {
                    executor.submit(self._run_generation_task, task): task
                    for task in content_tasks
                }
                for future in as_completed(future_to_task):
                    task = future_to_task[future]
                    try:
                        completed[task.order_index] = future.result()
                    except Exception as _e:
                        logger.error(
                            f"Failed to generate {task.screenshot_id} for "
                            f"{task.device_frame_name}/{task.language}: {_e}"
                        )

        completed.update(self._execute_html_generation_tasks(html_tasks, worker_count))

        return [completed[index] for index in sorted(completed)]

    def _generate_localized_project(
        self, project_config: ProjectConfig, config_dir: Optional[Path] = None
    ) -> List[Path]:
        """Generate screenshots for all configured languages and devices."""

        # Handle both localized and non-localized projects
        if project_config.localization:
            localization_config = project_config.localization
            languages = localization_config.languages
            logger.info(f"🌍 Multi-language mode: {len(languages)} languages")
            logger.info(f"📝 Languages: {', '.join(languages)}")
        else:
            languages = ["en"]  # Default to English for non-localized projects
            localization_config = None
            logger.info("🌍 Single language mode")

        # Initialize localization components only if needed
        if not config_dir:
            config_dir = Path.cwd()

        xcstrings_manager = None
        content_resolver = None

        if localization_config:
            xcstrings_manager = XCStringsManager(localization_config, config_dir)
            content_resolver = LocalizedContentResolver(xcstrings_manager)

            # Extract all text keys from all screenshots
            all_text_keys = set()
            for screenshot_def in self._all_screenshot_variants(project_config):
                if screenshot_def.content:
                    text_keys = content_resolver.extract_text_keys_from_content(
                        screenshot_def.content
                    )
                    all_text_keys.update(text_keys)
                if screenshot_def.variables:
                    all_text_keys.update(screenshot_def.variables.values())

            logger.info(f"🔤 Found {len(all_text_keys)} unique text keys")

            # Create or update xcstrings file
            if not xcstrings_manager.xcstrings_exists():
                logger.info("📝 Creating XCStrings file")
                xcstrings_manager.create_xcstrings_file(all_text_keys)
            else:
                logger.info("📝 Updating XCStrings file with new keys")
                xcstrings_manager.update_xcstrings_with_new_keys(all_text_keys)

        # Get defaults
        defaults = project_config.defaults or {}
        default_background = defaults.get("background")

        displays = project_config.project.resolved_displays()
        logger.info(f"🧵 Parallel workers: {project_config.project.parallel_workers}")

        tasks: List[GenerationTask] = []
        for display in displays:
            label = f" ({display.name} display)" if display.name else ""
            logger.info(f"📱 Processing device: {display.device}{label}")
            logger.info(f"📐 Output size: {display.output_size}")
            tasks.extend(
                self._build_generation_tasks(
                    project_config,
                    config_dir=config_dir,
                    localization_config=localization_config,
                    xcstrings_manager=xcstrings_manager,
                    content_resolver=content_resolver,
                    default_background=default_background,
                    device=display.device,
                    output_size=display.output_size,
                    languages=languages,
                    screenshots=project_config.screenshots_for_display(display.name),
                )
            )
        for index, task in enumerate(tasks):
            task.order_index = index
        device = ", ".join(display.device for display in displays)

        all_results = self._execute_generation_tasks(
            tasks, project_config.project.parallel_workers
        )

        # Clean up HTML renderer if used
        if self._html_renderer:
            self._html_renderer.close()
            self._html_renderer = None

        logger.info(
            f"🎉 Project complete! Generated {len(all_results)} screenshots "
            f"for {device} across {len(languages)} language(s)"
        )
        return all_results

    def _resolve_output_path(
        self,
        output_dir: str,
        screenshot_name: str,
        config_dir: Optional[Path] = None,
    ) -> Path:
        """Resolve output path relative to config directory."""  # noqa: D401
        output_path = Path(output_dir) / f"{screenshot_name}.png"

        if config_dir:
            # Make path relative to config directory
            if not output_path.is_absolute():
                output_path = config_dir / output_path

        return output_path

    def _convert_to_screenshot_config(
        self,
        screenshot_def: Any,
        device_frame: Any,
        default_background: Any,
        output_dir: str,
        config_dir: Optional[Path] = None,
        screenshot_id: Optional[str] = None,
        output_size: Optional[Tuple[int, int]] = None,
        language: Optional[str] = None,
        base_language: Optional[str] = None,
    ) -> Optional[ScreenshotConfig]:
        """Convert ScreenshotDefinition to ScreenshotConfig for generation."""

        # Process content items and collect ALL images
        image_configs = []
        text_overlays = []
        highlight_configs: List[Dict[str, Any]] = []
        zoom_configs: List[Dict[str, Any]] = []

        # Process all content items to collect images, text, highlights, and zooms
        for item in screenshot_def.content:
            if item.type == "image":
                # Resolve localized asset path
                if language and base_language:
                    # Use localized asset resolution
                    asset_path = resolve_localized_asset(
                        item.asset or "", language, base_language, config_dir
                    )
                else:
                    # Non-localized fallback
                    asset_path = (
                        item.asset
                        if isinstance(item.asset, str)
                        else (item.asset or "")
                    )

                # Handle absolute vs relative paths
                if not asset_path:
                    source_image_path = ""
                elif Path(asset_path).is_absolute():
                    source_image_path = asset_path
                elif config_dir and asset_path:
                    # Resolve relative paths against config directory
                    try:
                        source_image_path = str((config_dir / asset_path).resolve())
                    except (OSError, ValueError):
                        source_image_path = asset_path
                else:
                    source_image_path = asset_path

                image_scale = item.scale or 1.0
                image_position = item.position or ["50%", "50%"]  # Default to center
                image_alignment = getattr(item, "alignment", "center") or "center"

                # Store image configuration including frame and rotation settings
                image_rotation = getattr(item, "rotation", 0) or 0
                image_config = {
                    "path": source_image_path,
                    "scale": image_scale,
                    "position": image_position,
                    "alignment": image_alignment,
                    "frame": getattr(item, "frame", False),  # Capture frame setting
                    "rotation": image_rotation,  # Capture rotation setting
                }
                image_configs.append(image_config)
                logger.info(
                    f"📏 Image: scale={image_scale * 100:.0f}%, "
                    f"position={image_position}, "
                    f"alignment={image_alignment}, "
                    f"frame={getattr(item, 'frame', False)}, rotation={image_rotation}°"
                )
                # Continue processing more images instead of breaking

            elif item.type == "highlight":
                hl = {
                    "shape": item.shape,
                    "position": item.position,
                    "dimensions": item.dimensions,
                    "border_color": item.border_color,
                    "border_width": item.border_width,
                    "fill_color": item.fill_color,
                    "corner_radius": item.corner_radius,
                    "shadow": item.shadow,
                    "shadow_color": item.shadow_color,
                    "shadow_blur": item.shadow_blur,
                    "shadow_offset": item.shadow_offset,
                    "spotlight": item.spotlight,
                    "spotlight_color": item.spotlight_color,
                    "spotlight_opacity": item.spotlight_opacity,
                    "blur_background": item.blur_background,
                    "blur_radius": item.blur_radius,
                }
                highlight_configs.append(hl)

            elif item.type == "zoom":
                zm = {
                    "source_position": item.source_position,
                    "source_size": item.source_size,
                    "display_position": item.display_position or item.position,
                    "display_size": item.display_size,
                    "shape": item.shape or "circle",
                    "border_color": item.border_color,
                    "border_width": item.border_width,
                    "corner_radius": item.corner_radius,
                    "connector": item.connector,
                    "connector_color": item.connector_color,
                    "connector_width": item.connector_width,
                    "connector_style": item.connector_style,
                    "connector_fill": item.connector_fill,
                    "shadow": item.shadow,
                    "shadow_color": item.shadow_color,
                    "shadow_blur": item.shadow_blur,
                    "shadow_offset": item.shadow_offset,
                    "source_indicator": item.source_indicator,
                    "source_indicator_style": item.source_indicator_style,
                    "zoom_level": item.zoom_level,
                }
                zoom_configs.append(zm)

        # Skip if no images found
        if not image_configs:
            logger.warning(f"No images found for {screenshot_id}")
            return None

        # Validate that all image paths exist
        for img_config in image_configs:
            img_path = str(img_config["path"])
            if not img_path or not Path(img_path).exists():
                logger.error(f"Source image not found: {img_path}")
                if not img_path:
                    raise ConfigurationError("Image asset path is empty or missing")
                else:
                    raise ConfigurationError(f"Image asset not found: {img_path}")

        # Use first image for canvas sizing (backward compatibility)
        # TODO: Could be enhanced to calculate optimal canvas size from all images
        primary_image_config = image_configs[0]
        from PIL import Image

        img_path_str = str(primary_image_config["path"])
        source_image = Image.open(img_path_str)
        original_width, original_height = source_image.size
        scale_raw = primary_image_config["scale"]
        # Ensure scale is a numeric value
        if isinstance(scale_raw, (int, float)):
            image_scale_val = float(scale_raw)
        else:
            image_scale_val = float(str(scale_raw))

        # Calculate scaled image dimensions
        scaled_width = int(original_width * image_scale_val)
        scaled_height = int(original_height * image_scale_val)
        logger.info(
            f"📐 Original: {original_width}×{original_height} → "
            f"Scaled: {scaled_width}×{scaled_height}"
        )

        # Use project-level output_size for canvas dimensions
        if output_size:
            canvas_width, canvas_height = output_size
            logger.info(
                f"📐 Canvas: {canvas_width}×{canvas_height} (project output size)"
            )
        else:
            # Fallback for backward compatibility (shouldn't happen with new config)
            canvas_width, canvas_height = scaled_width + 400, scaled_height + 800
            logger.warning("No output_size specified, using content-based sizing")

        # Check frame setting: None=use default, True=force frame, False=no frame
        frame_setting = getattr(screenshot_def, "frame", None)
        if frame_setting is False:
            should_use_frame = False  # Explicitly disabled
        else:
            should_use_frame = bool(
                device_frame
            )  # Use default logic if frame is None or True

        # Now process text overlays with correct canvas dimensions
        for item in screenshot_def.content:
            if item.type == "text":
                # Convert to TextOverlay
                if item.content:
                    raw_alignment = getattr(item, "alignment", "center") or "center"
                    if raw_alignment == "left":
                        alignment: Literal["left", "center", "right"] = "left"
                    elif raw_alignment == "right":
                        alignment = "right"
                    else:
                        alignment = "center"
                    position = self._convert_position(
                        item.position, (canvas_width, canvas_height)
                    )
                    text_overlay = TextOverlay(
                        content=item.content,
                        position=position,
                        font_size=item.size or 24,
                        font_weight=getattr(item, "weight", "normal") or "normal",
                        font_family=resolve_font_family(
                            getattr(item, "font_family", "Arial") or "Arial",
                            config_dir,
                        ),
                        color=item.color,  # Don't default to black if gradient
                        # is provided
                        gradient=item.gradient,  # Pass gradient configuration
                        alignment=alignment,
                        anchor=self._text_anchor_from_alignment(alignment),
                        max_width=item.max_width,
                        max_lines=item.max_lines,
                        min_font_size=item.min_size,
                        max_height=item.max_height,
                        stroke_width=getattr(item, "stroke_width", None),
                        stroke_color=getattr(item, "stroke_color", None),
                        stroke_gradient=getattr(item, "stroke_gradient", None),
                        box=getattr(item, "box", None),
                    )
                    if item.line_height is not None:
                        text_overlay.line_height = item.line_height
                    text_overlays.append(text_overlay)

        # Create background config with priority: screenshot background >
        # default background > white
        background_config = None
        if screenshot_def.background:
            # Use per-screenshot background if specified
            background_config = screenshot_def.background
        elif default_background:
            # Fallback to project default background
            default_background_type = default_background.get("type", "solid")
            background_config = GradientConfig(
                type=default_background_type,
                colors=default_background.get(
                    "colors",
                    [] if default_background_type == "transparent" else ["#ffffff"],
                ),
                direction=default_background.get("direction", 0),
                positions=default_background.get("positions"),
                center=default_background.get("center"),
                radius=default_background.get("radius"),
                start_angle=default_background.get("start_angle"),
            )
        else:
            # Final fallback to white background
            background_config = GradientConfig(type="solid", colors=["#ffffff"])

        # Create screenshot config with calculated dimensions
        # For backward compatibility, use primary image in main config
        img_pos = primary_image_config["position"]
        img_position_list = img_pos if isinstance(img_pos, list) else None

        # Ensure screenshot_id is not None
        if screenshot_id is None:
            screenshot_id = "screenshot"

        scale_raw2 = primary_image_config["scale"]
        # Ensure scale is a numeric value
        if isinstance(scale_raw2, (int, float)):
            scale_val = float(scale_raw2)
        else:
            scale_val = float(str(scale_raw2))

        config = ScreenshotConfig(
            name=screenshot_id,
            source_image=str(primary_image_config["path"]),
            device_frame=device_frame if should_use_frame else None,
            output_size=(canvas_width, canvas_height),  # Dynamic size based on content
            background=background_config,
            text_overlays=text_overlays,
            image_position=img_position_list,
            image_scale=scale_val,
            image_frame=bool(primary_image_config["frame"]),
            output_path=str(
                self._resolve_output_path(output_dir, screenshot_id, config_dir)
            ),
        )

        # Store ALL image configurations as custom attribute
        # for multi-image support
        config._image_configs = image_configs  # type: ignore[attr-defined]
        config._scaled_dimensions = (  # type: ignore[attr-defined]
            scaled_width,
            scaled_height,
        )
        config._highlight_configs = highlight_configs  # type: ignore[attr-defined]
        config._zoom_configs = zoom_configs  # type: ignore[attr-defined]

        return config

    @staticmethod
    def _text_anchor_from_alignment(
        alignment: Literal["left", "center", "right"],
    ) -> Literal["center-left", "center", "center-right"]:
        """Map project text alignment to the corresponding horizontal anchor.

        Project YAML exposes only left/center/right alignment. We keep the
        existing vertical centering behavior, but make the x-position reference
        match the chosen alignment so pixel offsets remain stable.
        """
        if alignment == "left":
            return "center-left"
        if alignment == "right":
            return "center-right"
        return "center"

    @staticmethod
    def _calculate_horizontal_position(
        requested_x: int, content_width: int, alignment: str
    ) -> int:
        """Resolve top-left x from the requested x and horizontal alignment."""
        if alignment == "left":
            return requested_x
        if alignment == "right":
            return requested_x - content_width
        return requested_x - content_width // 2

    def _convert_position(
        self, position: list[str], canvas_size: tuple[int, int]
    ) -> tuple[int, int]:
        """Convert percentage or pixel position to absolute pixels."""
        canvas_width, canvas_height = canvas_size

        x = self._parse_position_value(position[0], canvas_width)
        y = self._parse_position_value(position[1], canvas_height)

        return (x, y)
