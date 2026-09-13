"""Image Packer Worker"""

from pathlib import Path
from PySide6.QtCore import QThread, Signal, QCoreApplication


from .._utils import ensure_src_path


class PackerWorker(QThread):
    """Worker thread for image packing to avoid blocking UI."""

    log_signal = Signal(str, str)  # (message, level)
    progress_signal = Signal(int)  # progress percentage
    finished_signal = Signal(bool, str, dict)  # (success, message, results)

    def __init__(
        self,
        image_path: str,
        watermark_path: str,
        watermark_mode: str,
        protection_level: str = "none",
        copyright_info: str = "ARIS",
        text_watermark_content: str = "",
        watermark_type: str = "none",
        output_directory: str = "",
        watermark_scale: float = 0.4,
        watermark_opacity: float = 0.3,
        watermark_rotation: float = 0.0,
        tile_gap: int = 0,
        tile_stagger: bool = False,
        text_bold: bool = False,
        text_italic: bool = False,
        text_stroke_width: int = 0,
        text_shadow: bool = False,
        declaration_json: str = "",
    ):
        super().__init__()
        self.image_path = Path(image_path)
        self.watermark_path = Path(watermark_path) if watermark_path else None
        self.watermark_mode = watermark_mode
        self.protection_level = protection_level
        self.copyright_info = copyright_info
        self.text_watermark_content = text_watermark_content
        self.watermark_type = watermark_type
        self.output_directory = Path(output_directory) if output_directory else None
        self.watermark_scale = watermark_scale
        self.watermark_opacity = watermark_opacity
        self.watermark_rotation = watermark_rotation
        self.tile_gap = tile_gap
        self.tile_stagger = tile_stagger
        self.text_bold = text_bold
        self.text_italic = text_italic
        self.text_stroke_width = text_stroke_width
        self.text_shadow = text_shadow
        self.declaration_json = declaration_json

    def run(self):
        """Execute packing in background thread."""
        try:
            ensure_src_path()

            try:
                from tools.packer.logic import (
                    DeliveryPacker,
                    WatermarkMode,
                    create_text_watermark,
                    declaration_from_json,
                )
            except ImportError as e:
                raise Exception(QCoreApplication.translate("PackerWorker", "无法加载打包核心模块: %s") % e)

            if not self.image_path.exists():
                self.finished_signal.emit(
                    False, QCoreApplication.translate("PackerWorker", "输入文件不存在: %s") % self.image_path, {}
                )
                return

            self.log_signal.emit(
                QCoreApplication.translate("PackerWorker", "加载图片: %s") % self.image_path.name, "info"
            )

            packer = DeliveryPacker(
                watermark_opacity=self.watermark_opacity,
                protection_level=self.protection_level,
                copyright_info=self.copyright_info,
            )

            # Handle text watermark → generate temp PNG
            watermark_path_to_use = self.watermark_path
            temp_text_watermark = None
            if self.watermark_type == "text" and self.text_watermark_content:
                self.log_signal.emit(QCoreApplication.translate("PackerWorker", "正在生成文字水印..."), "info")
                try:
                    temp_text_watermark = create_text_watermark(
                        self.text_watermark_content,
                        bold=self.text_bold,
                        italic=self.text_italic,
                        stroke_width=self.text_stroke_width,
                        shadow=self.text_shadow,
                    )
                    watermark_path_to_use = temp_text_watermark
                except Exception as e:
                    self.log_signal.emit(
                        QCoreApplication.translate("PackerWorker", "文字水印生成失败: %s") % e, "warning"
                    )

            wm_mode = WatermarkMode.CENTER if self.watermark_mode == "center" else WatermarkMode.TILE
            declaration_lines, declaration_position, declaration_aigc = declaration_from_json(self.declaration_json)

            self.progress_signal.emit(10)

            # Output to custom dir or source dir
            output_dir_path = (
                self.output_directory if (self.output_directory and self.output_directory.exists()) else None
            )

            output_dir, results = packer.process_image(
                self.image_path,
                watermark_path=watermark_path_to_use,
                watermark_mode=wm_mode,
                output_dir=output_dir_path,
                progress_callback=lambda msg: self.log_signal.emit(msg, "info"),
                watermark_scale=self.watermark_scale,
                watermark_rotation=self.watermark_rotation,
                tile_gap=self.tile_gap,
                tile_stagger=self.tile_stagger,
                declaration_lines=declaration_lines,
                declaration_position=declaration_position,
                declaration_aigc=declaration_aigc,
            )

            # Clean up temp text watermark
            if temp_text_watermark and temp_text_watermark.exists():
                try:
                    temp_text_watermark.unlink()
                except Exception:
                    pass

            self.progress_signal.emit(100)

            # Open output in explorer
            import subprocess
            import sys

            out_file = results.get("output")
            try:
                if sys.platform == "win32" and out_file:
                    subprocess.Popen(["explorer", "/select,", str(out_file)])
                elif sys.platform == "win32":
                    subprocess.Popen(["explorer", str(output_dir)])
            except Exception as e:
                self.log_signal.emit(QCoreApplication.translate("PackerWorker", "无法打开输出目录: %s") % e, "warning")

            self.finished_signal.emit(
                True,
                QCoreApplication.translate("PackerWorker", "打包完成: %s")
                % (out_file.name if out_file else output_dir),
                results,
            )

        except Exception as e:
            import traceback
            from .watermark_worker import watermark_error_text

            self.log_signal.emit(f"{e}\n{traceback.format_exc()}", "error")
            self.finished_signal.emit(False, watermark_error_text(e), {})
