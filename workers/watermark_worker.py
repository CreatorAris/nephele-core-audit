"""Background watermark inspection and encrypted key backup."""

import json
import logging
from pathlib import Path

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QThread, QUrl, Signal

from .._utils import ensure_src_path

logger = logging.getLogger(__name__)


# Keep dynamically translated headless errors discoverable by lupdate.
_WATERMARK_ERROR_MESSAGES = (
    QT_TRANSLATE_NOOP("WatermarkError", "水印署名不能为空或包含控制字符"),
    QT_TRANSLATE_NOOP("WatermarkError", "水印署名最多 32 个 UTF-8 字节（通常为 10 个汉字或 32 个英文字母）"),
    QT_TRANSLATE_NOOP("WatermarkError", "图片尺寸不足以嵌入隐形水印，请使用更大的图片"),
    QT_TRANSLATE_NOOP("WatermarkError", "隐形水印回读校验失败，图片未导出"),
    QT_TRANSLATE_NOOP("WatermarkError", "隐形水印嵌入失败，图片未导出"),
    QT_TRANSLATE_NOOP("WatermarkError", "水印提取器运行失败，无法判断图片是否含有水印"),
    QT_TRANSLATE_NOOP("WatermarkError", "不支持的水印保护级别"),
    QT_TRANSLATE_NOOP("WatermarkError", "导出文件的水印校验失败，原有文件已保留"),
    QT_TRANSLATE_NOOP("WatermarkError", "图片保存失败，请检查输出位置；原有文件已保留"),
    QT_TRANSLATE_NOOP("WatermarkError", "水印密钥无法读取或保存，请从备份恢复；原密钥文件已保留"),
    QT_TRANSLATE_NOOP("WatermarkError", "水印密钥已变化，请重新导出图片"),
    QT_TRANSLATE_NOOP("WatermarkError", "无法保存水印记录，图片尚未导出"),
    QT_TRANSLATE_NOOP("WatermarkError", "请输入密钥备份密码"),
    QT_TRANSLATE_NOOP("WatermarkError", "备份文件不能覆盖正在使用的水印密钥"),
    QT_TRANSLATE_NOOP("WatermarkError", "备份密码至少需要 8 个字符"),
    QT_TRANSLATE_NOOP("WatermarkError", "水印密钥备份失败，请检查保存位置"),
    QT_TRANSLATE_NOOP("WatermarkError", "备份无法解密：请检查密码和备份文件"),
    QT_TRANSLATE_NOOP("WatermarkError", "无法保留原密钥文件，恢复已停止"),
    QT_TRANSLATE_NOOP("WatermarkError", "无法保存恢复的水印密钥"),
)


def watermark_error_text(error: Exception) -> str:
    """Localize known watermark failures at the Qt boundary."""
    from tools.packer.watermark_keys import WatermarkError

    current = error
    while current is not None:
        if isinstance(current, WatermarkError):
            return QCoreApplication.translate("WatermarkError", str(current))
        current = current.__cause__ or current.__context__
    return str(error)


class WatermarkExtractWorker(QThread):
    """Inspect watermark authentication without blocking the UI."""

    finished = Signal(str)
    inspectionReady = Signal(str)
    logMessage = Signal(str, str)

    def __init__(self, image_path: str):
        super().__init__()
        self.image_path = image_path

    def run(self) -> None:
        try:
            ensure_src_path()
            from PIL import Image
            from tools.packer.watermark_protection import inspect_watermark

            with Image.open(Path(self.image_path)) as image:
                result = inspect_watermark(image)
        except Exception as exc:
            logger.exception("Watermark inspection failed")
            message = QCoreApplication.translate("WatermarkExtractWorker", "水印检查失败：%s") % watermark_error_text(
                exc
            )
            self.logMessage.emit(message, "error")
            result = {"status": "error", "text": "", "mark_id": "", "message": message}

        self.inspectionReady.emit(json.dumps(result, ensure_ascii=False))
        self.finished.emit(result.get("text", ""))


class WatermarkKeysWorker(QThread):
    """Encrypt or restore watermark keys outside the GUI thread."""

    finished = Signal(str, bool, str)

    def __init__(self, action: str, file_url: str, password: str):
        super().__init__()
        self.action = action
        url = QUrl(file_url)
        self.path = url.toLocalFile() if url.isLocalFile() else file_url
        self.password = password

    def run(self) -> None:
        try:
            from tools.packer.watermark_protection import export_watermark_keys, import_watermark_keys

            if self.action == "backup":
                export_watermark_keys(self.path, self.password)
                message = QCoreApplication.translate("WatermarkKeysWorker", "水印密钥备份已保存，请妥善保管文件和密码")
            elif self.action == "restore":
                count = import_watermark_keys(self.path, self.password)
                message = (
                    QCoreApplication.translate("WatermarkKeysWorker", "已恢复水印密钥（%s 组），现有密钥已保留") % count
                )
            else:
                raise ValueError("Unknown watermark key operation")
            self.finished.emit(self.action, True, message)
        except Exception as exc:
            logger.exception("Watermark key %s failed", self.action)
            message = QCoreApplication.translate("WatermarkKeysWorker", "水印密钥操作失败：%s") % watermark_error_text(
                exc
            )
            self.finished.emit(self.action, False, message)
        finally:
            self.password = ""
