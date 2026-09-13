"""
Nephele Workshop - Delivery Packer Logic
Developer: ArisFusion Studio

核心功能：图像加载、可见水印、声明烧录（©/许可/转载立场/AIGC标识）、隐形水印 — 单文件输出
（旧的多尺寸交付导出 HD/预览/缩略图已移除）
"""

import json
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, Tuple, Callable

from PIL import Image, ImageDraw, ImageFont, ImageFilter
from .watermark_protection import file_sha256, protect_image, save_with_watermark


class WatermarkMode(Enum):
    """水印模式枚举"""

    CENTER = "center"  # 居中大水印
    TILE = "tile"  # 全屏平铺水印


class PackerError(Exception):
    """打包器自定义异常"""

    pass


class DeliveryPacker:
    """
    交付文件打包器

    功能：
    - 加载多种格式图片（PNG/JPG/PSD）
    - 生成高清版（无损PNG）
    - 生成预览版（带水印，尺寸调整）
    - 生成缩略图
    - 统一输出管理
    """

    # 默认配置
    DEFAULT_PREVIEW_MAX_SIZE = 1920
    DEFAULT_THUMBNAIL_MAX_SIZE = 500
    DEFAULT_WATERMARK_OPACITY = 0.3  # 水印透明度 (0.0-1.0)

    def __init__(
        self,
        preview_max_size: int = DEFAULT_PREVIEW_MAX_SIZE,
        thumbnail_max_size: int = DEFAULT_THUMBNAIL_MAX_SIZE,
        watermark_opacity: float = DEFAULT_WATERMARK_OPACITY,
        protection_level: str = "none",
        copyright_info: str = "© ArisFusion Studio",
        text_watermark_content: str = "",
        output_folder_name: str = "Delivery_Pack",
    ):
        """
        初始化打包器

        Args:
            preview_max_size: 预览版长边最大尺寸（像素）
            thumbnail_max_size: 缩略图长边最大尺寸（像素）
            watermark_opacity: 水印不透明度 (0.0-1.0)
            protection_level: AI保护级别 ("none", "invisible")
            copyright_info: 版权信息（用于隐形水印）
            text_watermark_content: 文字水印内容
            output_folder_name: 输出文件夹名称
        """
        self.preview_max_size = preview_max_size
        self.thumbnail_max_size = thumbnail_max_size
        self.watermark_opacity = max(0.0, min(1.0, watermark_opacity))
        self.protection_level = protection_level
        self.copyright_info = copyright_info
        self.text_watermark_content = text_watermark_content
        self.output_folder_name = output_folder_name

    def load_image(self, file_path: Path) -> Image.Image:
        """
        加载图片（支持 PNG/JPG/PSD）

        Args:
            file_path: 图片文件路径

        Returns:
            PIL Image 对象

        Raises:
            PackerError: 文件不存在或格式不支持时抛出
        """
        if not file_path.exists():
            raise PackerError(f"文件不存在: {file_path}")

        suffix = file_path.suffix.lower()

        try:
            # 处理标准图片格式
            if suffix in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]:
                img = Image.open(file_path)
                # PNG/WEBP保持透明度，JPG转为RGB
                if suffix in [".png", ".webp"] and img.mode in ("RGBA", "LA", "PA"):
                    # 已有alpha通道，保持
                    return img
                elif suffix in [".png", ".webp"]:
                    # PNG/WEBP但无alpha，转为RGBA以支持后续透明水印
                    return img.convert("RGBA")
                else:
                    # JPG/BMP不支持透明，转为RGB
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    return img

            # 处理 PSD 文件
            elif suffix in [".psd", ".psb"]:
                try:
                    from psd_tools import PSDImage

                    psd = PSDImage.open(file_path)
                    # 合并所有可见图层并转换为 PIL Image
                    img = psd.composite()
                    if img.mode != "RGBA":
                        img = img.convert("RGBA")
                    return img
                except ImportError:
                    raise PackerError("PSD 文件需要 psd-tools 库支持\n请运行: pip install psd-tools")
            else:
                raise PackerError(f"不支持的文件格式: {suffix}\n支持的格式: .PNG, .JPG, .PSD")

        except PackerError:
            raise
        except Exception as e:
            raise PackerError(f"加载图片失败: {str(e)}")

    def save_hd_version(self, image: Image.Image, output_path: Path) -> Path:
        """
        保存高清版（无损 PNG）

        Args:
            image: PIL Image 对象
            output_path: 输出文件路径

        Returns:
            保存的文件路径
        """
        try:
            # 确保输出目录存在
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # 使用水印安全保存（保留原始字节避免二次编码）
            save_with_watermark(image, str(output_path))
            return output_path

        except Exception as e:
            raise PackerError(f"保存高清版失败: {str(e)}")

    @staticmethod
    def crop_to_ratio(
        image: Image.Image,
        target_w: int,
        target_h: int,
    ) -> Image.Image:
        """
        中心裁切到目标宽高比。

        如果原图已经是目标比例（误差 < 0.01），直接返回副本。

        Args:
            image: 原始图片
            target_w: 目标宽度比例值（如 16）
            target_h: 目标高度比例值（如 9）

        Returns:
            裁切后的图片（新对象）
        """
        img_w, img_h = image.size
        target_ratio = target_w / target_h
        img_ratio = img_w / img_h

        # 已经是目标比例，无需裁切
        if abs(img_ratio - target_ratio) < 0.01:
            return image.copy()

        if img_ratio > target_ratio:
            # 图片更宽 → 裁左右
            new_w = int(img_h * target_ratio)
            left = (img_w - new_w) // 2
            return image.crop((left, 0, left + new_w, img_h))
        else:
            # 图片更高 → 裁上下
            new_h = int(img_w / target_ratio)
            top = (img_h - new_h) // 2
            return image.crop((0, top, img_w, top + new_h))

    def resize_image(self, image: Image.Image, max_size: int, resample: int = Image.LANCZOS) -> Image.Image:
        """
        调整图片尺寸（保持宽高比，长边限制）

        Args:
            image: 原始图片
            max_size: 长边最大尺寸（像素）
            resample: 重采样算法

        Returns:
            调整后的图片
        """
        width, height = image.size

        # 如果图片已经小于目标尺寸，不放大
        if width <= max_size and height <= max_size:
            return image.copy()

        # 计算缩放比例（长边限制）
        if width > height:
            new_width = max_size
            new_height = int(height * (max_size / width))
        else:
            new_height = max_size
            new_width = int(width * (max_size / height))

        return image.resize((new_width, new_height), resample)

    def apply_watermark(
        self,
        image: Image.Image,
        watermark_path: Path,
        mode: WatermarkMode = WatermarkMode.CENTER,
        scale: float = 0.4,
        rotation: float = 0.0,
        tile_gap: int = 0,
        tile_stagger: bool = False,
    ) -> Image.Image:
        """
        Apply watermark to image.

        Args:
            image: Base image
            watermark_path: Watermark image path
            mode: Watermark mode (center/tile)
            scale: Watermark scale relative to base image width (0.05-2.0)
            rotation: Rotation angle in degrees (0-360)
            tile_gap: Extra gap between tiles in pixels (0-500)
            tile_stagger: Offset odd rows by half for brick pattern

        Returns:
            Image with watermark applied
        """
        if not watermark_path.exists():
            raise PackerError(f"水印文件不存在: {watermark_path}")

        try:
            watermark = Image.open(watermark_path)
            if watermark.mode != "RGBA":
                watermark = watermark.convert("RGBA")

            output = image.copy()

            if mode == WatermarkMode.CENTER:
                output = self._apply_center_watermark(output, watermark, scale, rotation)
            elif mode == WatermarkMode.TILE:
                output = self._apply_tile_watermark(output, watermark, scale, rotation, tile_gap, tile_stagger)

            return output

        except PackerError:
            raise
        except Exception as e:
            raise PackerError(f"应用水印失败: {str(e)}")

    def _apply_center_watermark(
        self, image: Image.Image, watermark: Image.Image, scale: float, rotation: float = 0.0
    ) -> Image.Image:
        """Apply single centered watermark with optional rotation."""
        img_width, img_height = image.size
        wm_width = int(img_width * scale)
        wm_height = int(watermark.size[1] * (wm_width / watermark.size[0]))

        watermark_resized = watermark.resize((wm_width, wm_height), Image.LANCZOS)
        watermark_with_opacity = self._adjust_opacity(watermark_resized, self.watermark_opacity)

        # Rotate if needed (expand=True to avoid clipping)
        if rotation != 0.0:
            watermark_with_opacity = watermark_with_opacity.rotate(-rotation, resample=Image.BICUBIC, expand=True)

        # Center on image
        rw, rh = watermark_with_opacity.size
        x = (img_width - rw) // 2
        y = (img_height - rh) // 2

        output = image.copy()
        output.paste(watermark_with_opacity, (x, y), watermark_with_opacity)
        return output

    def _apply_tile_watermark(
        self,
        image: Image.Image,
        watermark: Image.Image,
        scale: float,
        rotation: float = 0.0,
        tile_gap: int = 0,
        tile_stagger: bool = False,
    ) -> Image.Image:
        """Apply tiled watermark with rotation, gap, and stagger support."""
        img_width, img_height = image.size

        wm_width = int(img_width * scale)
        wm_height = int(watermark.size[1] * (wm_width / watermark.size[0]))

        watermark_resized = watermark.resize((wm_width, wm_height), Image.LANCZOS)
        watermark_with_opacity = self._adjust_opacity(watermark_resized, self.watermark_opacity)

        # Rotate single tile
        if rotation != 0.0:
            watermark_with_opacity = watermark_with_opacity.rotate(-rotation, resample=Image.BICUBIC, expand=True)

        rw, rh = watermark_with_opacity.size
        spacing_x = rw + tile_gap
        spacing_y = rh + tile_gap

        output = image.copy()
        row_idx = 0
        for y in range(-rh, img_height + rh, spacing_y):
            x_offset = (spacing_x // 2) if (tile_stagger and row_idx % 2 == 1) else 0
            for x in range(-rw + x_offset, img_width + rw, spacing_x):
                output.paste(watermark_with_opacity, (x, y), watermark_with_opacity)
            row_idx += 1

        return output

    def _adjust_opacity(self, image: Image.Image, opacity: float) -> Image.Image:
        """
        调整图片不透明度

        Args:
            image: 原始图片（RGBA模式）
            opacity: 不透明度 (0.0-1.0)

        Returns:
            调整后的图片
        """
        if image.mode != "RGBA":
            image = image.convert("RGBA")

        # 复制图片并调整 Alpha 通道
        img_copy = image.copy()
        alpha = img_copy.split()[3]
        alpha = alpha.point(lambda p: int(p * opacity))
        img_copy.putalpha(alpha)

        return img_copy

    def save_preview_version(
        self,
        image: Image.Image,
        output_path: Path,
        watermark_path: Optional[Path] = None,
        watermark_mode: WatermarkMode = WatermarkMode.CENTER,
        watermark_scale: float = 0.4,
        watermark_rotation: float = 0.0,
        tile_gap: int = 0,
        tile_stagger: bool = False,
    ) -> Path:
        """Save a resized preview with the requested visible and invisible marks."""
        try:
            preview = self.resize_image(image, self.preview_max_size)

            if watermark_path:
                preview = self.apply_watermark(
                    preview,
                    watermark_path,
                    watermark_mode,
                    scale=watermark_scale,
                    rotation=watermark_rotation,
                    tile_gap=tile_gap,
                    tile_stagger=tile_stagger,
                )

            if self.protection_level != "none":
                preview = protect_image(preview, self.protection_level, self.copyright_info)
                preview.info["nephele_original_sha256"] = image.info.get("nephele_original_sha256", "")
            if not save_with_watermark(preview, str(output_path)):
                raise PackerError("图片保存失败")
            return output_path

        except Exception as e:
            raise PackerError(f"保存预览版失败: {str(e)}")

    def save_thumbnail(self, image: Image.Image, output_path: Path) -> Path:
        """
        保存缩略图

        Args:
            image: 原始图片
            output_path: 输出文件路径

        Returns:
            保存的文件路径
        """
        try:
            # 调整尺寸
            thumbnail = self.resize_image(image, self.thumbnail_max_size)

            # 确保输出目录存在
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # 保存为 JPEG（缩略图不需要透明度，减小文件体积）
            # 如果有 Alpha 通道，先转换为 RGB
            if thumbnail.mode == "RGBA":
                # 创建白色背景
                background = Image.new("RGB", thumbnail.size, (255, 255, 255))
                background.paste(thumbnail, mask=thumbnail.split()[3])
                thumbnail = background
            elif thumbnail.mode != "RGB":
                thumbnail = thumbnail.convert("RGB")

            thumbnail.save(output_path, format="JPEG", quality=85, optimize=True)
            return output_path

        except Exception as e:
            raise PackerError(f"保存缩略图失败: {str(e)}")

    def process_image(
        self,
        input_path: Path,
        watermark_path: Optional[Path] = None,
        output_dir: Optional[Path] = None,
        watermark_mode: WatermarkMode = WatermarkMode.CENTER,
        progress_callback: Optional[Callable[[str], None]] = None,
        watermark_scale: float = 0.4,
        watermark_rotation: float = 0.0,
        tile_gap: int = 0,
        tile_stagger: bool = False,
        declaration_lines: Optional[list] = None,
        declaration_position: str = "bottom",
        declaration_aigc: bool = False,
    ) -> Tuple[Path, dict]:
        """
        一键打包处理图片（生成所有版本）

        Args:
            input_path: 输入图片路径
            watermark_path: 水印文件路径（可选）
            output_dir: 输出目录（可选，默认创建时间戳文件夹）
            watermark_mode: 水印模式
            progress_callback: 进度回调函数（可选）

        Returns:
            (输出目录路径, 输出文件信息字典)

        Raises:
            PackerError: 处理失败时抛出
        """
        try:

            def log(message: str):
                if progress_callback:
                    progress_callback(message)

            log("开始处理...")

            log(f"正在加载图片: {input_path.name}")
            original_hash = file_sha256(input_path) if self.protection_level != "none" else ""
            image = self.load_image(input_path)
            log(f"图片已加载 ({image.size[0]}x{image.size[1]})")

            # Determine output path
            if output_dir is None:
                output_dir = input_path.parent
            output_dir.mkdir(parents=True, exist_ok=True)

            base_name = input_path.stem
            result = image.copy()

            # 1. Apply visible watermark
            if watermark_path:
                log("正在应用水印...")
                result = self.apply_watermark(
                    result,
                    watermark_path,
                    watermark_mode,
                    scale=watermark_scale,
                    rotation=watermark_rotation,
                    tile_gap=tile_gap,
                    tile_stagger=tile_stagger,
                )

            # 2. Burn the declaration strip (©/license/repost-stance/handle).
            if declaration_lines:
                log("正在添加声明水印...")
                result = render_declaration_strip(result, declaration_lines, position=declaration_position)

            # 2b. GB 45438-2025 explicit AIGC label (opt-in).
            if declaration_aigc:
                log("正在添加 AIGC 标识...")
                result = render_aigc_label(result)

            # 3. Apply invisible watermark (last, so it covers the declaration too)
            if self.protection_level != "none":
                log("正在嵌入隐形水印...")
                result = protect_image(result, self.protection_level, self.copyright_info)
                if file_sha256(input_path) != original_hash:
                    raise PackerError("源图片在处理期间发生变化，请重新导出")
                result.info["nephele_original_sha256"] = original_hash

            # 4. Save single output
            suffix = "_wm" if watermark_path else "_pack"
            out_path = output_dir / f"{base_name}{suffix}.png"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if not save_with_watermark(result, str(out_path)):
                raise PackerError("图片保存失败")

            results = {"output": out_path}
            log(f"完成: {out_path.name}")

            return output_dir, results

        except PackerError:
            raise
        except Exception as e:
            raise PackerError(f"处理图片失败: {str(e)}")


# Bundled CJK-capable font — ships in assets/fonts (see core/resource_manifest),
# so text watermarks render Chinese/Japanese correctly on any machine instead of
# falling back to Arial (which renders CJK as tofu). Cached per (style, size).
_WATERMARK_FONT_CACHE: dict = {}


def _assets_fonts_dir() -> Path:
    """Locate the bundled assets/fonts directory in dev + Nuitka builds."""
    try:
        from core.build_info import is_frozen

        if is_frozen():
            import sys

            return Path(sys.executable).parent / "assets" / "fonts"
    except Exception:  # noqa: swallow — a frozen-path probe failure just falls through to the dev path
        pass
    # tools/packer/logic.py -> tools/packer -> tools -> repo root
    return Path(__file__).resolve().parent.parent.parent / "assets" / "fonts"


def _load_watermark_font(font_size: int, bold: bool) -> ImageFont.FreeTypeFont:
    """Load a CJK-capable watermark font (bundled ResourceHanRoundedCN).

    Falls back to Arial then PIL's default bitmap font only if the bundled file
    is missing — the bundled font is the expected path so CJK never tofus.
    """
    key = ("bold" if bold else "regular", font_size)
    cached = _WATERMARK_FONT_CACHE.get(key)
    if cached is not None:
        return cached

    fonts_dir = _assets_fonts_dir()
    bundled = fonts_dir / ("ResourceHanRoundedCN-Bold.ttf" if bold else "ResourceHanRoundedCN-Regular.ttf")
    candidates = [str(bundled)] + (["arialbd.ttf", "arial.ttf"] if bold else ["arial.ttf"])

    font = None
    for cand in candidates:
        try:
            font = ImageFont.truetype(cand, font_size)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    _WATERMARK_FONT_CACHE[key] = font
    return font


def create_text_watermark(
    text: str,
    font_size: int = 72,
    color: Tuple[int, int, int] = (255, 255, 255),
    output_path: Optional[Path] = None,
    bold: bool = False,
    italic: bool = False,
    stroke_width: int = 0,
    stroke_color: Tuple[int, int, int] = (0, 0, 0),
    shadow: bool = False,
    shadow_color: Tuple[int, int, int] = (0, 0, 0),
    shadow_offset: Optional[Tuple[int, int]] = None,
    shadow_blur: Optional[int] = None,
) -> Path:
    """
    Create a text watermark image (tightly cropped transparent PNG).

    Renders CJK-capable text (bundled ResourceHanRoundedCN) with optional
    outline (stroke), drop shadow, and synthetic italic — the styling that
    separates a premium watermark from a plain one.

    Args:
        text: Watermark text (Chinese/Japanese/Latin)
        font_size: Font size in pixels
        color: Text fill color (R, G, B)
        output_path: Output path (auto-generated if None)
        bold: Use the Bold font weight
        italic: Apply synthetic oblique (the bundled font has no italic face)
        stroke_width: Outline width in pixels (0 = no outline)
        stroke_color: Outline color (R, G, B)
        shadow: Draw a blurred drop shadow behind the text
        shadow_color: Shadow color (R, G, B)
        shadow_offset: Shadow (dx, dy); defaults to ~font_size/24
        shadow_blur: Shadow Gaussian blur radius; defaults to ~font_size/16
    """
    try:
        font = _load_watermark_font(font_size, bold)

        if shadow_offset is None:
            d = max(2, font_size // 24)
            shadow_offset = (d, d)
        if shadow_blur is None:
            shadow_blur = max(2, font_size // 16)

        # Measure text with the stroke included.
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        bbox = probe.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        # Per-side padding: stroke pads all sides; the shadow extends only in
        # its offset direction (plus the blur radius both ways), so a left/up
        # offset is padded on the left/top — never silently clipped.
        base = stroke_width + 4
        pad_l = base + (max(0, -shadow_offset[0]) + shadow_blur if shadow else 0)
        pad_r = base + (max(0, shadow_offset[0]) + shadow_blur if shadow else 0)
        pad_t = base + (max(0, -shadow_offset[1]) + shadow_blur if shadow else 0)
        pad_b = base + (max(0, shadow_offset[1]) + shadow_blur if shadow else 0)

        canvas_w = max(1, text_w + pad_l + pad_r)
        canvas_h = max(1, text_h + pad_t + pad_b)
        # Origin places the (possibly negative) bbox top-left inside the padding.
        origin = (pad_l - bbox[0], pad_t - bbox[1])

        img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))

        # Drop shadow: text in shadow color, offset, blurred, composited under.
        if shadow:
            shadow_layer = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
            ImageDraw.Draw(shadow_layer).text(
                (origin[0] + shadow_offset[0], origin[1] + shadow_offset[1]),
                text,
                font=font,
                fill=(*shadow_color, 255),
                stroke_width=stroke_width,
                stroke_fill=(*shadow_color, 255) if stroke_width > 0 else None,
            )
            shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(shadow_blur))
            img = Image.alpha_composite(img, shadow_layer)

        ImageDraw.Draw(img).text(
            origin,
            text,
            font=font,
            fill=(*color, 255),
            stroke_width=stroke_width,
            stroke_fill=(*stroke_color, 255) if stroke_width > 0 else None,
        )

        # Synthetic italic — ResourceHanRounded ships no italic face, so shear.
        # Pillow AFFINE maps dst->src: x_src = x_dst + shear*y_dst - shear*H.
        # That anchors the baseline (bottom) and pushes the top to the right
        # (standard forward italic); the -shear*H term keeps all glyphs inside
        # the right-expanded canvas instead of clipping the bottom off the left.
        if italic:
            shear = 0.25
            img = img.transform(
                (canvas_w + int(canvas_h * shear), canvas_h),
                Image.AFFINE,
                (1, shear, -shear * canvas_h, 0, 1, 0),
                resample=Image.BICUBIC,
            )

        # Crop to actual rendered content.
        content_bbox = img.getbbox()
        if content_bbox:
            img = img.crop(content_bbox)

        if output_path is None:
            output_path = Path(f"watermark_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")

        img.save(output_path, format="PNG")
        return output_path

    except Exception as e:
        raise PackerError(f"创建文字水印失败: {str(e)}")


# Brand scrim tint (mirrors gui/qml/core/Theme.qml midnight #1A1438).
_DECL_SCRIM_RGB = (26, 20, 56)


def build_declaration_lines(
    name: str = "",
    year: Optional[int] = None,
    handle: str = "",
    repost_ban: bool = False,
    no_ai: bool = False,
    hand_drawn: bool = False,
) -> list[str]:
    """Assemble compact declaration lines for the strip from artist choices.

    Line 1 = signature (© name year · @handle); line 2 = stance (手绘原创 ·
    無断転載禁止 · 禁止用于 AI 训练), each part included only when chosen. Wording
    is the artist's own statement (no third-party-cert claim); 無断転載禁止 reads
    natively in both Chinese and Japanese. Returns [] when nothing is selected.
    """
    lines: list[str] = []
    yr = year or datetime.now().year

    head: list[str] = []
    if name.strip():
        head.append(f"© {name.strip()} {yr}")
    if handle.strip():
        h = handle.strip()
        head.append(h if h.startswith("@") else "@" + h)
    if head:
        lines.append("  ·  ".join(head))

    stance: list[str] = []
    if hand_drawn:
        stance.append("手绘原创")
    if repost_ban:
        stance.append("無断転載禁止")
    if no_ai:
        stance.append("禁止用于 AI 训练")
    if stance:
        lines.append("  ·  ".join(stance))

    return lines


def declaration_from_json(raw: str) -> Tuple[list, str, bool]:
    """Parse a declaration-config JSON string into (lines, position, aigc).

    ``aigc`` is the opt-in "含AI生成内容" GB 45438 visible-label flag. Empty/
    malformed/disabled config yields ([], "bottom", False) so nothing is drawn.
    Shared by the pack and preview workers so both read config the same way.
    """
    if not raw:
        return [], "bottom", False
    try:
        cfg = json.loads(raw)
    except (ValueError, TypeError):  # malformed config just disables the strip
        return [], "bottom", False
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return [], "bottom", False
    lines = build_declaration_lines(
        name=str(cfg.get("name", "")),
        year=cfg.get("year") or None,
        handle=str(cfg.get("handle", "")),
        repost_ban=bool(cfg.get("repost_ban")),
        no_ai=bool(cfg.get("no_ai")),
        hand_drawn=bool(cfg.get("hand_drawn")),
    )
    position = cfg.get("position") or "bottom"
    return lines, (position if position in ("top", "bottom") else "bottom"), bool(cfg.get("aigc"))


# GB 45438-2025 explicit AIGC label: text must contain 人工智能/AI + 生成/合成,
# sit at an edge or corner, and be at least 5% of the image's shortest side.
_AIGC_MIN_HEIGHT_RATIO = 0.05
_AIGC_LABEL_TEXT = "含AI生成内容"


def render_aigc_label(
    image: Image.Image,
    text: str = _AIGC_LABEL_TEXT,
    corner: str = "bottom-right",
    min_height_ratio: float = _AIGC_MIN_HEIGHT_RATIO,
) -> Image.Image:
    """Burn the GB 45438-2025 explicit AIGC label as a corner badge.

    Compliance: text height >= 5% of the shortest side, edge/corner placement,
    wording contains 'AI'+'生成'. Drawn on a rounded translucent plate so it stays
    legible on any background. This is the visible label only; the implicit XMP/
    metadata label is intentionally not written here (it would declare a
    generation service a hand-finishing artist may not have).
    """
    base = image.convert("RGBA")
    if base is image:
        base = base.copy()
    try:
        W, H = base.size
        short_side = min(W, H)
        # Compliance: the RENDERED glyph height (not just the em box) must reach
        # 5% of the shortest side. CJK ink fills only ~90% of the em, so start
        # from the em estimate then bump until the measured height clears it.
        required_h = max(13, int(short_side * max(min_height_ratio, 0.05)))
        # textbbox height runs a few px over the actual ink span, so aim ~12%
        # above the 5% target — the real glyphs then clear the threshold.
        target_h = int(required_h * 1.12)
        draw = ImageDraw.Draw(base)
        font_size = target_h
        font = _load_watermark_font(font_size, bold=True)
        bbox = draw.textbbox((0, 0), text, font=font)
        th = bbox[3] - bbox[1]
        guard = 0
        while th < target_h and font_size < short_side and guard < 20:
            font_size += max(1, target_h - th)
            font = _load_watermark_font(font_size, bold=True)
            bbox = draw.textbbox((0, 0), text, font=font)
            th = bbox[3] - bbox[1]
            guard += 1
        tw = bbox[2] - bbox[0]
        pad = max(6, int(font_size * 0.35))
        plate_w, plate_h = tw + pad * 2, th + pad * 2
        margin = max(8, int(short_side * 0.02))

        right = corner.endswith("right")
        bottom = corner.startswith("bottom")
        x0 = (W - margin - plate_w) if right else margin
        y0 = (H - margin - plate_h) if bottom else margin

        radius = max(4, plate_h // 5)
        draw.rounded_rectangle([x0, y0, x0 + plate_w, y0 + plate_h], radius=radius, fill=(*_DECL_SCRIM_RGB, 200))
        # Text origin compensates for the bbox offset so it sits centered.
        draw.text((x0 + pad - bbox[0], y0 + pad - bbox[1]), text, font=font, fill=(255, 255, 255, 255))
        return base

    except Exception as e:
        raise PackerError(f"渲染 AIGC 标识失败: {str(e)}")


def render_declaration_strip(
    image: Image.Image,
    lines: list[str],
    *,
    position: str = "bottom",
    bg_opacity: float = 0.58,
    blur: bool = True,
    font_scale: float = 0.024,
    text_color: Tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    """Burn a soft frosted declaration band (©/license/repost-stance/handle).

    The band blends into the image via a vertical alpha gradient — fully
    transparent at its inner edge, frosting to a brand scrim at the image edge —
    so there is no hard boundary cutting the artwork. CJK text rides the frosted
    part with a soft shadow (no opaque plate). Text content (localized license /
    no-AI / signature lines) is supplied by the caller; this only renders.
    Returns a new RGBA image; empty ``lines`` returns an unchanged copy.

    Args:
        image: Base image.
        lines: Declaration text lines, top-to-bottom.
        position: "bottom" (default) or "top".
        bg_opacity: Peak scrim opacity at the image edge, 0..1.
        blur: Frost (blur) the backdrop under the band.
        font_scale: Line text height as a fraction of the image's shortest side.
        text_color: Text fill (R, G, B).
    """
    base = image.convert("RGBA")
    if base is image:
        # convert() returns the same object when the mode already matches —
        # copy so we never mutate the caller's image in place.
        base = base.copy()
    lines = [ln for ln in (lines or []) if ln and ln.strip()]
    if not lines:
        return base

    try:
        W, H = base.size
        short_side = min(W, H)
        font_size = max(13, int(short_side * font_scale))
        font = _load_watermark_font(font_size, bold=False)

        measure = ImageDraw.Draw(base)
        pad = max(8, int(font_size * 0.7))
        line_gap = max(2, int(font_size * 0.3))

        line_heights = []
        for ln in lines:
            b = measure.textbbox((0, 0), ln, font=font)
            line_heights.append(b[3] - b[1])
        text_block = sum(line_heights) + line_gap * (len(lines) - 1)
        # Extra height above the text gives the gradient room to fade in.
        strip_h = min(H, text_block + pad * 2 + int(font_size * 1.4))

        y0 = (H - strip_h) if position == "bottom" else 0

        # Frost = blurred + scrim; blend it into the untouched crop with a
        # vertical alpha ramp so the band dissolves into the image (no hard edge).
        orig = base.crop((0, y0, W, y0 + strip_h)).convert("RGBA")
        treated = orig.filter(ImageFilter.GaussianBlur(radius=max(4, strip_h * 0.18))) if blur else orig.copy()
        scrim = Image.new("RGBA", orig.size, (*_DECL_SCRIM_RGB, int(255 * max(0.0, min(1.0, bg_opacity)))))
        treated = Image.alpha_composite(treated, scrim)

        ramp = [int(((i / max(1, strip_h - 1)) ** 1.3) * 255) for i in range(strip_h)]
        if position == "top":
            ramp.reverse()
        grad = Image.new("L", (1, strip_h))
        grad.putdata(ramp)
        mask = grad.resize((W, strip_h))
        base.paste(Image.composite(treated, orig, mask), (0, y0))

        # Text in the frosted (darker) part, soft shadow for legibility (no plate).
        draw = ImageDraw.Draw(base)
        ty = (y0 + strip_h - pad - text_block) if position == "bottom" else (y0 + pad)
        for ln, lh in zip(lines, line_heights):
            draw.text((pad + 2, ty + 2), ln, font=font, fill=(0, 0, 0, 150))
            draw.text((pad, ty), ln, font=font, fill=(*text_color, 255))
            ty += lh + line_gap

        return base

    except Exception as e:
        raise PackerError(f"渲染声明水印失败: {str(e)}")
