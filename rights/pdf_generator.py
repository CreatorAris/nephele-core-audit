"""
Nephele - 数字存证 PDF 报告生成器
生成精致的"作品出生证"风格数字指纹存证报告

支持两种模式：
- simple: 简洁存证（仅成品文件，无源文件/无预览图）
- full:   完整存证（含源文件 + 成品图预览，更精致的证书）

Developer: ArisFusion Studio
"""

import io
import math
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Optional
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.shapes import Drawing, Rect, String, Line, Circle, Polygon

logger = logging.getLogger(__name__)

# ===== Brand Colors — Fairy Purple 粉紫色主题 (from Theme.qml) =====
_PURPLE = colors.HexColor("#CEACE0")
_PURPLE_LIGHT = colors.HexColor("#E0C5ED")
_PURPLE_DARK = colors.HexColor("#C498D3")
_PURPLE_DEEP = colors.HexColor("#9B7AAF")
_PURPLE_BG = colors.HexColor("#F8F3FB")
_PURPLE_BG_MID = colors.HexColor("#F0E8F5")

_FAIRY_GOLD = colors.HexColor("#D4A574")
_FAIRY_GOLD_LIGHT = colors.HexColor("#E8C9A8")
_FAIRY_GOLD_DARK = colors.HexColor("#B8895A")
_FAIRY_PINK = colors.HexColor("#F5E1E1")

_TEXT_PRIMARY = colors.HexColor("#333333")
_TEXT_SECONDARY = colors.HexColor("#666666")
_TEXT_TERTIARY = colors.HexColor("#999999")

_BG_LIGHT = colors.HexColor("#F8F6FB")
_BORDER_LIGHT = colors.HexColor("#E8ECF0")
_BORDER_MEDIUM = colors.HexColor("#D0D5DD")

# ===== Font Registration (module-level singleton) =====
_CHINESE_FONT_NAME: Optional[str] = None


def _register_chinese_font_once() -> str:
    """Register Chinese font once at module level."""
    global _CHINESE_FONT_NAME
    if _CHINESE_FONT_NAME is not None:
        return _CHINESE_FONT_NAME

    import platform

    system = platform.system()

    if system == "Windows":
        font_paths = [
            ("C:/Windows/Fonts/simhei.ttf", None),
            ("C:/Windows/Fonts/msyh.ttc", 0),
            ("C:/Windows/Fonts/simsun.ttc", 0),
            ("C:/Windows/Fonts/simkai.ttf", None),
        ]
    elif system == "Darwin":
        font_paths = [
            ("/System/Library/Fonts/PingFang.ttc", 0),
            ("/System/Library/Fonts/STHeiti Light.ttc", 0),
        ]
    else:
        font_paths = [
            ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
            ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", None),
        ]

    for font_path, subfontIndex in font_paths:
        if Path(font_path).exists():
            try:
                if subfontIndex is not None:
                    pdfmetrics.registerFont(TTFont("NepheleChinese", font_path, subfontIndex=subfontIndex))
                else:
                    pdfmetrics.registerFont(TTFont("NepheleChinese", font_path))
                _CHINESE_FONT_NAME = "NepheleChinese"
                logger.info("成功注册中文字体: %s", font_path)
                return _CHINESE_FONT_NAME
            except Exception as e:
                logger.warning("字体注册失败 %s: %s", font_path, e)
                continue

    logger.warning("未找到中文字体，PDF 中文将显示为方块")
    _CHINESE_FONT_NAME = "Helvetica"
    return _CHINESE_FONT_NAME


# Fonts registered per name (registerFont must run once per name).
_REGISTERED_FONTS: Dict[str, str] = {}


def _register_font_for_locale(locale: str) -> str:
    """Register and return a font that covers the certificate's language.

    A PDF is built in a single language, so one font per document is enough.
    simhei (Chinese) carries kana but has no Hangul, so ja falls back cleanly
    but ko needs its own face — hence the per-locale candidate lists.
    """
    import platform

    system = platform.system()
    # (registered_name, path, subfontIndex), best first; falls through to default.
    if system == "Windows":
        groups = {
            "ko_KR": [("NepheleKO", "C:/Windows/Fonts/malgun.ttf", None)],
            "ja_JP": [("NepheleJA", "C:/Windows/Fonts/YuGothM.ttc", 0),
                      ("NepheleJA2", "C:/Windows/Fonts/msgothic.ttc", 0)],
            "zh_TW": [("NepheleZHTW", "C:/Windows/Fonts/msjh.ttc", 0)],
        }
        default = [("NepheleChinese", "C:/Windows/Fonts/simhei.ttf", None),
                   ("NepheleZHYaHei", "C:/Windows/Fonts/msyh.ttc", 0)]
    elif system == "Darwin":
        groups = {
            "ko_KR": [("NepheleKO", "/System/Library/Fonts/AppleSDGothicNeo.ttc", 0)],
            "ja_JP": [("NepheleJA", "/System/Library/Fonts/Hiragino Sans GB.ttc", 0)],
        }
        default = [("NepheleChinese", "/System/Library/Fonts/PingFang.ttc", 0)]
    else:  # Linux — rely on Noto CJK / wqy if present
        groups = {}
        default = [("NepheleNoto", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
                   ("NepheleChinese", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0)]

    for name, path, idx in groups.get(locale, []) + default:
        if name in _REGISTERED_FONTS:
            return _REGISTERED_FONTS[name]
        if Path(path).exists():
            try:
                if idx is not None:
                    pdfmetrics.registerFont(TTFont(name, path, subfontIndex=idx))
                else:
                    pdfmetrics.registerFont(TTFont(name, path))
                _REGISTERED_FONTS[name] = name
                logger.info("已注册 PDF 字体 (%s): %s", locale, path)
                return name
            except Exception as e:
                logger.warning("字体注册失败 %s: %s", path, e)
                continue

    logger.warning("未找到 %s 对应字体，回退 Helvetica", locale)
    return "Helvetica"


# ===== Image Extensions =====
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"}
_SOURCE_EXTS = {".psd", ".psb", ".clip", ".sai", ".sai2", ".kra", ".procreate"}


# ===== Localized strings =====
# Every user-facing string on the certificate lives here, keyed by locale.
# Technical tokens (RFC 3161 / Merkle Tree / SHA-256 / C2PA) stay in English
# across all locales on purpose. Only zh_CN keeps mainland-specific legal
# contacts; every other locale genericises them.
_STR: Dict[str, Dict] = {
    "zh_CN": {
        "num": "cjk",
        "title": "数字指纹存证报告",
        "subtitle": "RFC 3161 第三方可信时间戳 · SHA-256",
        "badge_full": "✦ 完整存证 · Full Certification ✦",
        "sum_generated": "生成时间", "sum_files": "文件数量", "sum_fingerprint": "作品指纹",
        "sum_level": "存证等级", "level_full": "完整存证",
        "author_heading": "作者信息", "author_name": "作者名称", "author_insp": "创作灵感",
        "preview_heading": "作品预览",
        "preview_desc": "以下缩略图为本次存证的成品图预览，完整原图已纳入数字指纹计算。",
        "preview_none": "（无可预览的图片文件）", "preview_more": "... 以及其他 {n} 张图片",
        "source_heading": "源文件存证",
        "source_desc": "以下源文件（工程文件）已纳入本次存证。源文件的存在可进一步证明创作者身份，"
                       "因为只有原作者才会持有创作工程文件。",
        "source_headers": ["#", "源文件名称", "格式", "文件哈希 (SHA-256)"],
        "source_note": "💡 <b>提示：</b>源文件（如.PSD/.CLIP）包含图层、历史记录等创作过程信息，"
                       "在版权纠纷中具有更强的证据力。建议妥善保管源文件及本存证报告。",
        "worklist_heading": "作品清单",
        "worklist_headers": ["#", "作品名称", "创建日期", "文件哈希 (SHA-256)"],
        "worklist_none": "（无作品记录）",
        "fp_heading": "数字指纹",
        "fp_desc": "以下根哈希值通过Merkle Tree算法聚合本批次所有文件的SHA-256哈希生成，"
                   "是整个批次作品的唯一数字指纹。任何文件的微小变动都会导致根哈希完全不同。",
        "fp_algo": "算法", "fp_count": "文件数量",
        "ts_heading": "时间戳证明",
        "ts_issuer": "颁发机构", "ts_ts": "时间戳", "ts_hash": "哈希值", "ts_algo": "算法",
        "ts_official": "✦  RFC 3161 官方时间戳", "ts_local": "✦  本地时间戳",
        "verify_heading": "在线验证",
        "verify_desc": "扫描下方二维码或访问验证链接，核验本报告及存证数据的真实性。",
        "disc_heading": "重要声明",
        "disc_body": (
            "<b>免责声明：</b>本报告由{NW}技术工具自动生成，"
            "仅提供数字证据的技术记录，包括文件哈希值、时间戳信息和Merkle Tree验证数据。<br/><br/>"
            "本报告<b>不构成法律意见或司法鉴定结论</b>。"
            "报告中的技术信息需配合其他证据使用，具体法律效力由司法机关或专业律师判断。<br/><br/>"
            "使用本报告进行维权时，建议：<br/>"
            "1. 咨询专业律师评估证据完整性<br/>"
            "2. 必要时申请司法鉴定或公证<br/>"
            "3. 保留其他辅助证据（创作过程、发布记录等）<br/><br/>"
            "技术支持与法律咨询是两个独立的专业领域，{NW}仅负责前者。"
            "我们不提供法律咨询、诉讼代理或法律意见书服务，也不对任何法律纠纷的结果承担责任。<br/><br/>"
            "<b>如需法律帮助，请联系：</b><br/>"
            "· 中国版权保护中心：12426.cn<br/>"
            "· 法律援助热线：12348<br/>"
            "· 或咨询当地律师事务所"
        ),
    },
    "en_US": {
        "num": "roman",
        "title": "Digital Fingerprint &amp; Timestamp Report",
        "subtitle": "RFC 3161 trusted timestamp · SHA-256",
        "badge_full": "✦ Full Certification ✦",
        "sum_generated": "Generated", "sum_files": "Files", "sum_fingerprint": "Fingerprint",
        "sum_level": "Level", "level_full": "Full",
        "author_heading": "Author Information", "author_name": "Author Name", "author_insp": "Inspiration",
        "preview_heading": "Work Preview",
        "preview_desc": "Thumbnails of the certified artwork are shown below. Original files are included in the digital fingerprint.",
        "preview_none": "(No previewable images)", "preview_more": "... and {n} more images",
        "source_heading": "Source Files",
        "source_desc": "The following source/project files are included in this certification. "
                       "Their existence further proves authorship, as only the original creator "
                       "possesses the project files.",
        "source_headers": ["#", "Source File", "Format", "File Hash (SHA-256)"],
        "source_note": "💡 <b>Note:</b> Source files (e.g. .PSD/.CLIP) contain layers and creation "
                       "history, providing stronger evidence in copyright disputes.",
        "worklist_heading": "Work List",
        "worklist_headers": ["#", "Work Title", "Creation Date", "File Hash (SHA-256)"],
        "worklist_none": "(No works recorded)",
        "fp_heading": "Digital Fingerprint",
        "fp_desc": "The root hash below is generated by aggregating all file SHA-256 hashes "
                   "using the Merkle Tree algorithm. Any minor change to any file will "
                   "produce a completely different root hash.",
        "fp_algo": "Algorithm", "fp_count": "File Count",
        "ts_heading": "Timestamp Proof",
        "ts_issuer": "Issuer", "ts_ts": "Timestamp", "ts_hash": "Hash", "ts_algo": "Algorithm",
        "ts_official": "✦  RFC 3161 Official", "ts_local": "✦  Local Timestamp",
        "verify_heading": "Online Verification",
        "verify_desc": "Scan the QR code below or visit the verification link to verify this report.",
        "disc_heading": "Important Disclaimer",
        "disc_body": (
            "<b>Disclaimer:</b> This report is automatically generated by "
            "the {NW} technical tool, providing only technical records "
            "of digital evidence, including file hash values, timestamp information, "
            "and Merkle Tree verification data.<br/><br/>"
            "This report <b>does not constitute legal advice or forensic conclusions</b>. "
            "The technical information must be used in conjunction with other evidence. "
            "Legal validity is determined by judicial authorities or professional lawyers.<br/><br/>"
            "When using this report for rights protection, it is recommended to:<br/>"
            "1. Consult professional lawyers to assess evidence integrity<br/>"
            "2. Apply for judicial appraisal or notarization when necessary<br/>"
            "3. Retain other supporting evidence (creation process, publication records, etc.)<br/><br/>"
            "Technical support and legal consultation are two independent professional fields. "
            "{NW} is only responsible for the former.<br/><br/>"
            "For legal assistance, consult a qualified lawyer or a legal-aid service in your jurisdiction."
        ),
    },
    "ja_JP": {
        "num": "cjk",
        "title": "デジタル指紋・タイムスタンプ報告書",
        "subtitle": "RFC 3161 タイムスタンプ · SHA-256",
        "badge_full": "✦ 完全証明 · Full Certification ✦",
        "sum_generated": "生成日時", "sum_files": "ファイル数", "sum_fingerprint": "作品フィンガープリント",
        "sum_level": "証明レベル", "level_full": "完全証明",
        "author_heading": "作者情報", "author_name": "作者名", "author_insp": "インスピレーション",
        "preview_heading": "作品プレビュー",
        "preview_desc": "以下は本証明対象作品のサムネイルです。オリジナルファイルはデジタルフィンガープリントに含まれています。",
        "preview_none": "（プレビュー可能な画像がありません）", "preview_more": "... 他 {n} 枚の画像",
        "source_heading": "ソースファイル証明",
        "source_desc": "以下のソース（制作）ファイルが本証明に含まれています。制作ファイルは原作者のみが保持するため、"
                       "著作者であることをさらに裏付けます。",
        "source_headers": ["#", "ソースファイル", "形式", "ファイルハッシュ (SHA-256)"],
        "source_note": "💡 <b>ヒント：</b>ソースファイル（.PSD/.CLIP など）はレイヤーや制作履歴を含み、"
                       "著作権紛争においてより強い証拠力を持ちます。",
        "worklist_heading": "作品リスト",
        "worklist_headers": ["#", "作品名", "作成日", "ファイルハッシュ (SHA-256)"],
        "worklist_none": "（作品記録なし）",
        "fp_heading": "デジタルフィンガープリント",
        "fp_desc": "以下のルートハッシュは、全ファイルのSHA-256ハッシュをMerkle Treeアルゴリズムで集約して生成され、"
                   "本バッチ作品の唯一のデジタルフィンガープリントです。ファイルにわずかな変更があってもルートハッシュは完全に異なります。",
        "fp_algo": "アルゴリズム", "fp_count": "ファイル数",
        "ts_heading": "タイムスタンプ証明",
        "ts_issuer": "発行機関", "ts_ts": "タイムスタンプ", "ts_hash": "ハッシュ値", "ts_algo": "アルゴリズム",
        "ts_official": "✦  RFC 3161 公式タイムスタンプ", "ts_local": "✦  ローカルタイムスタンプ",
        "verify_heading": "オンライン検証",
        "verify_desc": "下のQRコードをスキャンするか、検証リンクにアクセスして本レポートの真正性を確認できます。",
        "disc_heading": "重要な注意事項",
        "disc_body": (
            "<b>免責事項：</b>本レポートは{NW}の技術ツールにより自動生成され、"
            "ファイルハッシュ値・タイムスタンプ情報・Merkle Tree検証データなど、"
            "デジタル証拠の技術的記録のみを提供します。<br/><br/>"
            "本レポートは<b>法的助言や鑑定結論を構成するものではありません</b>。"
            "技術情報は他の証拠と併せて使用する必要があり、法的効力は司法機関または専門家によって判断されます。<br/><br/>"
            "権利保護に本レポートを用いる際は、以下を推奨します：<br/>"
            "1. 専門の弁護士に証拠の完全性を評価してもらう<br/>"
            "2. 必要に応じて司法鑑定または公証を申請する<br/>"
            "3. その他の補助証拠（制作過程、公開記録など）を保管する<br/><br/>"
            "技術サポートと法律相談は独立した専門領域であり、{NW}は前者のみを担当します。<br/><br/>"
            "<b>法的支援が必要な場合は、</b>お住まいの地域の弁護士会または法律相談窓口にご相談ください。"
        ),
    },
    "zh_TW": {
        "num": "cjk",
        "title": "數位指紋存證報告",
        "subtitle": "RFC 3161 第三方可信時間戳 · SHA-256",
        "badge_full": "✦ 完整存證 · Full Certification ✦",
        "sum_generated": "生成時間", "sum_files": "檔案數量", "sum_fingerprint": "作品指紋",
        "sum_level": "存證等級", "level_full": "完整存證",
        "author_heading": "作者資訊", "author_name": "作者名稱", "author_insp": "創作靈感",
        "preview_heading": "作品預覽",
        "preview_desc": "以下縮圖為本次存證的成品圖預覽，完整原圖已納入數位指紋計算。",
        "preview_none": "（無可預覽的圖片檔案）", "preview_more": "... 以及其他 {n} 張圖片",
        "source_heading": "原始檔存證",
        "source_desc": "以下原始檔（工程檔）已納入本次存證。原始檔的存在可進一步證明創作者身分，"
                       "因為只有原作者才會持有創作工程檔。",
        "source_headers": ["#", "原始檔名稱", "格式", "檔案雜湊 (SHA-256)"],
        "source_note": "💡 <b>提示：</b>原始檔（如.PSD/.CLIP）包含圖層、歷史紀錄等創作過程資訊，"
                       "在版權糾紛中具有更強的證據力。建議妥善保管原始檔及本存證報告。",
        "worklist_heading": "作品清單",
        "worklist_headers": ["#", "作品名稱", "建立日期", "檔案雜湊 (SHA-256)"],
        "worklist_none": "（無作品紀錄）",
        "fp_heading": "數位指紋",
        "fp_desc": "以下根雜湊值透過Merkle Tree演算法聚合本批次所有檔案的SHA-256雜湊生成，"
                   "是整個批次作品的唯一數位指紋。任何檔案的微小變動都會導致根雜湊完全不同。",
        "fp_algo": "演算法", "fp_count": "檔案數量",
        "ts_heading": "時間戳記證明",
        "ts_issuer": "簽發機構", "ts_ts": "時間戳記", "ts_hash": "雜湊值", "ts_algo": "演算法",
        "ts_official": "✦  RFC 3161 官方時間戳記", "ts_local": "✦  本機時間戳記",
        "verify_heading": "線上驗證",
        "verify_desc": "掃描下方 QR Code 或造訪驗證連結，核驗本報告及存證資料的真實性。",
        "disc_heading": "重要聲明",
        "disc_body": (
            "<b>免責聲明：</b>本報告由{NW}技術工具自動生成，"
            "僅提供數位證據的技術記錄，包括檔案雜湊值、時間戳記資訊和Merkle Tree驗證資料。<br/><br/>"
            "本報告<b>不構成法律意見或司法鑑定結論</b>。"
            "報告中的技術資訊需配合其他證據使用，具體法律效力由司法機關或專業律師判斷。<br/><br/>"
            "使用本報告進行維權時，建議：<br/>"
            "1. 諮詢專業律師評估證據完整性<br/>"
            "2. 必要時申請司法鑑定或公證<br/>"
            "3. 保留其他輔助證據（創作過程、發布紀錄等）<br/><br/>"
            "技術支援與法律諮詢是兩個獨立的專業領域，{NW}僅負責前者。<br/><br/>"
            "<b>如需法律協助，請洽詢您所在地區的律師公會或法律諮詢服務。</b>"
        ),
    },
    "ko_KR": {
        "num": "roman",
        "title": "디지털 지문·타임스탬프 보고서",
        "subtitle": "RFC 3161 타임스탬프 · SHA-256",
        "badge_full": "✦ 완전 인증 · Full Certification ✦",
        "sum_generated": "생성 시간", "sum_files": "파일 수", "sum_fingerprint": "작품 지문",
        "sum_level": "인증 등급", "level_full": "완전 인증",
        "author_heading": "작성자 정보", "author_name": "작성자 이름", "author_insp": "창작 노트",
        "preview_heading": "작품 미리보기",
        "preview_desc": "아래 썸네일은 이번 인증 대상 작품의 미리보기이며, 원본 파일은 디지털 지문 계산에 포함되어 있습니다.",
        "preview_none": "(미리볼 수 있는 이미지가 없습니다)", "preview_more": "... 외 {n}장의 이미지",
        "source_heading": "소스 파일 인증",
        "source_desc": "다음 소스(작업) 파일이 이번 인증에 포함되었습니다. 작업 파일은 원작자만이 보유하므로 "
                       "저작자임을 더욱 뒷받침합니다.",
        "source_headers": ["#", "소스 파일", "형식", "파일 해시 (SHA-256)"],
        "source_note": "💡 <b>참고:</b> 소스 파일(.PSD/.CLIP 등)은 레이어와 작업 이력을 포함하여 "
                       "저작권 분쟁에서 더 강력한 증거가 됩니다.",
        "worklist_heading": "작품 목록",
        "worklist_headers": ["#", "작품명", "생성일", "파일 해시 (SHA-256)"],
        "worklist_none": "(기록된 작품 없음)",
        "fp_heading": "디지털 지문",
        "fp_desc": "아래 루트 해시는 모든 파일의 SHA-256 해시를 Merkle Tree 알고리즘으로 집계하여 생성된, "
                   "해당 배치 작품의 고유한 디지털 지문입니다. 어떤 파일이든 미세한 변경이 있으면 루트 해시가 완전히 달라집니다.",
        "fp_algo": "알고리즘", "fp_count": "파일 수",
        "ts_heading": "타임스탬프 증명",
        "ts_issuer": "발급 기관", "ts_ts": "타임스탬프", "ts_hash": "해시값", "ts_algo": "알고리즘",
        "ts_official": "✦  RFC 3161 공식 타임스탬프", "ts_local": "✦  로컬 타임스탬프",
        "verify_heading": "온라인 검증",
        "verify_desc": "아래 QR 코드를 스캔하거나 검증 링크에 접속하여 본 보고서의 진위를 확인하세요.",
        "disc_heading": "중요 고지",
        "disc_body": (
            "<b>면책 조항:</b> 본 보고서는 {NW} 기술 도구에 의해 자동 생성되며, "
            "파일 해시값, 타임스탬프 정보, Merkle Tree 검증 데이터 등 디지털 증거의 기술적 기록만을 제공합니다.<br/><br/>"
            "본 보고서는 <b>법적 조언이나 감정 결론을 구성하지 않습니다</b>. "
            "기술 정보는 다른 증거와 함께 사용해야 하며, 법적 효력은 사법 기관 또는 전문가가 판단합니다.<br/><br/>"
            "권리 보호를 위해 본 보고서를 사용할 때는 다음을 권장합니다:<br/>"
            "1. 전문 변호사에게 증거의 완전성을 평가받으십시오<br/>"
            "2. 필요 시 사법 감정 또는 공증을 신청하십시오<br/>"
            "3. 기타 보조 증거(제작 과정, 공개 기록 등)를 보관하십시오<br/><br/>"
            "기술 지원과 법률 상담은 독립된 전문 영역이며, {NW}는 전자만을 담당합니다.<br/><br/>"
            "<b>법적 지원이 필요하시면</b> 거주 지역의 변호사회 또는 법률 상담 창구에 문의하십시오."
        ),
    },
}

# CJK numerals for section headings (zh_CN / zh_TW / ja_JP); roman for the rest.
_ZH_NUMBERS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]
_EN_NUMBERS = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"]


def _locale_pack(locale: str) -> Dict:
    """Return the string pack for a locale, falling back to English."""
    return _STR.get(locale, _STR["en_US"])


class PDFGenerator:
    """
    数字指纹存证报告 PDF 生成器 — "作品出生证"风格

    设计理念：
    - 仪式感：作为作品的"出生证明"，需要精致的装饰和庄重的氛围
    - 品牌一致：粉紫色 (Fairy Purple) + 金色 (Fairy Gold) 双色搭配
    - 可读性：左对齐排版，避免中英混排间距问题
    - 两级区分：simple（简洁存证）vs full（完整存证，更高证据力）
    """

    def __init__(self, output_path: Path, cert_mode: str = "simple"):
        """
        Args:
            output_path: PDF 输出路径
            cert_mode: 证书模式
                - "simple": 简洁存证（TimestampView，无源文件/无图片预览）
                - "full":   完整存证（RightsView，含源文件 + 图片预览缩略图）
        """
        self.output_path = Path(output_path)
        self.story: list = []
        self.chinese_font = _register_chinese_font_once()
        self.cert_mode = cert_mode
        self._setup_custom_styles()

    @property
    def is_full(self) -> bool:
        return self.cert_mode == "full"

    def _setup_custom_styles(self):
        """设置自定义样式体系"""
        self.styles = getSampleStyleSheet()
        cf = self.chinese_font

        self.styles.add(
            ParagraphStyle(
                name="ReportTitle",
                fontSize=28,
                textColor=_PURPLE_DEEP,
                spaceAfter=2,
                alignment=TA_CENTER,
                fontName=cf,
                leading=36,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="ReportSubtitle",
                fontSize=11,
                textColor=_TEXT_TERTIARY,
                spaceAfter=6,
                alignment=TA_CENTER,
                fontName=cf,  # CJK-capable: subtitle may be zh/ja/ko, not just Latin
                leading=14,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="CertNumber",
                fontSize=9,
                textColor=_PURPLE_DARK,
                spaceAfter=16,
                alignment=TA_CENTER,
                fontName="Courier",
                leading=12,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="Body",
                fontSize=10.5,
                textColor=_TEXT_PRIMARY,
                spaceAfter=8,
                alignment=TA_LEFT,
                leading=16,
                fontName=cf,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="BodyLight",
                fontSize=10,
                textColor=_TEXT_SECONDARY,
                spaceAfter=6,
                alignment=TA_LEFT,
                leading=15,
                fontName=cf,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="BodyCenter",
                fontSize=10,
                textColor=_TEXT_SECONDARY,
                spaceAfter=6,
                alignment=TA_CENTER,
                leading=15,
                fontName=cf,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="Label",
                fontSize=10,
                textColor=_TEXT_SECONDARY,
                fontName=cf,
                leading=14,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="Value",
                fontSize=10.5,
                textColor=_TEXT_PRIMARY,
                fontName=cf,
                leading=15,
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="HashCode",
                fontSize=9.5,
                fontName="Courier",
                textColor=_PURPLE_DEEP,
                backColor=_PURPLE_BG,
                borderWidth=0.5,
                borderColor=_PURPLE_LIGHT,
                borderPadding=(6, 8, 6, 8),
                spaceAfter=8,
                leading=14,
                wordWrap="CJK",
            )
        )
        self.styles.add(
            ParagraphStyle(
                name="Disclaimer",
                fontSize=8.5,
                textColor=_TEXT_TERTIARY,
                alignment=TA_LEFT,
                fontName=cf,
                leading=13,
                leftIndent=12,
                rightIndent=12,
            )
        )

    # ================================================================
    #   PUBLIC API
    # ================================================================

    def generate(
        self,
        manifest_data: Dict,
        root_hash: str,
        timestamp_info: Dict,
        verification_url: str,
        locale: str = "zh_CN",
        image_paths: Optional[List[Path]] = None,
    ) -> Path:
        """
        生成完整的 PDF 报告

        Args:
            manifest_data: 清单数据（作者、作品列表等）
            root_hash: Merkle Root Hash
            timestamp_info: 时间戳信息
            verification_url: 在线验证 URL
            locale: 语言
            image_paths: 图片文件路径列表（full 模式用于嵌入预览缩略图）
        """
        # Locale-aware font: pick the face that covers this document's language
        # (Hangul needs its own; simhei covers zh + kana) and rebuild the styles
        # that bake the font name in, before any story content is laid out.
        self.chinese_font = _register_font_for_locale(locale)
        self._setup_custom_styles()

        doc = SimpleDocTemplate(
            str(self.output_path),
            pagesize=A4,
            rightMargin=2.2 * cm,
            leftMargin=2.2 * cm,
            topMargin=2.5 * cm,
            bottomMargin=2.2 * cm,
        )
        self.story = []

        # ── 构建章节序号计数器 ──
        self._section_counter = 0

        self._add_title_block(root_hash, locale)
        self._add_summary_bar(timestamp_info, manifest_data, root_hash, locale)
        self._add_author_section(manifest_data, locale)

        # full 模式：在作品清单前增加"作品预览"章节
        if self.is_full and image_paths:
            self._add_preview_section(image_paths, locale)

        self._add_work_list(manifest_data, locale)

        # full 模式：增加"源文件存证"章节
        if self.is_full:
            self._add_source_files_section(manifest_data, locale)

        self._add_fingerprint_section(root_hash, manifest_data, locale)
        self._add_timestamp_section(timestamp_info, locale)
        self._add_verification_section(verification_url, locale)
        self._add_disclaimer(locale)

        doc.build(self.story, onFirstPage=self._draw_first_page, onLaterPages=self._draw_later_page)
        logger.info("PDF 报告已生成 (mode=%s): %s", self.cert_mode, self.output_path)
        return self.output_path

    # ================================================================
    #   SECTION NUMBER HELPER
    # ================================================================

    def _next_section(self, locale: str) -> str:
        """返回下一个章节序号（zh_CN/zh_TW/ja_JP 用中文数字，其余用罗马数字）"""
        idx = self._section_counter
        self._section_counter += 1
        table = _ZH_NUMBERS if _locale_pack(locale)["num"] == "cjk" else _EN_NUMBERS
        return table[idx] if idx < len(table) else str(idx + 1)

    # ================================================================
    #   PAGE TEMPLATE
    # ================================================================

    def _draw_corner_ornament(
        self, canvas, x: float, y: float, size: float, mirror_h: bool = False, mirror_v: bool = False
    ):
        """在指定位置绘制一个角落装饰花纹"""
        canvas.saveState()
        canvas.translate(x, y)
        sx = -1 if mirror_h else 1
        sy = -1 if mirror_v else 1
        canvas.scale(sx, sy)

        s = size
        canvas.setStrokeColor(_PURPLE_LIGHT)
        canvas.setLineWidth(0.8)

        # L 形角线
        canvas.line(0, 0, s * 0.6, 0)
        canvas.line(0, 0, 0, s * 0.6)

        # 角落小圆弧装饰
        canvas.setStrokeColor(_FAIRY_GOLD_LIGHT)
        canvas.setLineWidth(0.5)
        canvas.arc(-s * 0.08, -s * 0.08, s * 0.16, s * 0.16, 0, 90)

        # 小菱形
        canvas.setFillColor(_PURPLE_LIGHT)
        canvas.setFillAlpha(0.5)
        d = s * 0.06
        p = canvas.beginPath()
        p.moveTo(s * 0.22, 0)
        p.lineTo(s * 0.22 + d, d)
        p.lineTo(s * 0.22 + d * 2, 0)
        p.lineTo(s * 0.22 + d, -d)
        p.close()
        canvas.drawPath(p, fill=1, stroke=0)
        canvas.setFillAlpha(1.0)

        canvas.restoreState()

    def _draw_page_common(self, canvas, doc):
        """所有页面共享的绘制元素"""
        canvas.saveState()
        pw, ph = A4
        margin = 2.2 * cm

        # ── 顶部粉紫色条 ──
        stripe_h = 6
        canvas.setFillColor(_PURPLE)
        canvas.rect(0, ph - stripe_h, pw, stripe_h, fill=1, stroke=0)
        # 下方金色细线
        canvas.setStrokeColor(_FAIRY_GOLD_LIGHT)
        canvas.setLineWidth(0.3)
        canvas.line(0, ph - stripe_h - 1, pw, ph - stripe_h - 1)

        # ── 左侧装饰色条 ──
        canvas.setFillColor(_PURPLE_LIGHT)
        canvas.setFillAlpha(0.12)
        canvas.rect(0, 0, 3.5, ph, fill=1, stroke=0)
        canvas.setFillAlpha(1.0)

        # ── 四角装饰花纹 ──
        orn_s = 28
        orn_m = 18
        self._draw_corner_ornament(canvas, orn_m, ph - orn_m, orn_s, False, True)
        self._draw_corner_ornament(canvas, pw - orn_m, ph - orn_m, orn_s, True, True)
        self._draw_corner_ornament(canvas, orn_m, orn_m, orn_s, False, False)
        self._draw_corner_ornament(canvas, pw - orn_m, orn_m, orn_s, True, False)

        # ── full 模式：额外的内边框装饰线 ──
        if self.is_full:
            canvas.setStrokeColor(_FAIRY_GOLD_LIGHT)
            canvas.setLineWidth(0.25)
            canvas.setStrokeAlpha(0.4)
            inset = 12
            canvas.rect(inset, inset, pw - 2 * inset, ph - 2 * inset, fill=0, stroke=1)
            canvas.setStrokeAlpha(1.0)

        # ── 页眉 ──
        y_header = ph - 2.2 * cm
        canvas.setStrokeColor(_BORDER_LIGHT)
        canvas.setLineWidth(0.4)
        canvas.line(margin, y_header, pw - margin, y_header)
        canvas.setFont(self.chinese_font, 7)
        canvas.setFillColor(_TEXT_TERTIARY)
        canvas.drawString(margin, y_header + 4, "Nephele Workshop  ·  Digital Fingerprint & Timestamp Report")

        # full 模式：页眉右侧标注 "完整存证 / Full Certification"
        if self.is_full:
            canvas.setFont(self.chinese_font, 6.5)
            canvas.setFillColor(_FAIRY_GOLD_DARK)
            canvas.drawRightString(pw - margin, y_header + 4, "✦ Full Certification")

        # ── 页脚 ──
        y_footer = 1.4 * cm
        canvas.setStrokeColor(_BORDER_LIGHT)
        canvas.setLineWidth(0.4)
        canvas.line(margin, y_footer + 10, pw - margin, y_footer + 10)

        canvas.setFont(self.chinese_font, 6.5)
        canvas.setFillColor(_TEXT_TERTIARY)
        canvas.drawString(margin, y_footer, "Powered by Nephele Workshop  ·  ArisFusion Studio")

        page_num = canvas.getPageNumber()
        canvas.drawRightString(pw - margin, y_footer, f"- {page_num} -")

        canvas.restoreState()

    def _draw_first_page(self, canvas, doc):
        """首页：共享元素 + 额外的装饰"""
        self._draw_page_common(canvas, doc)

        canvas.saveState()
        pw, ph = A4

        # ── 首页顶部的星号装饰（标题上方） ──
        cx = pw / 2
        y_stars = ph - 3.2 * cm

        if self.is_full:
            # full 模式：5 颗星 + 更大更亮
            canvas.setFillColor(_FAIRY_GOLD)
            canvas.setFillAlpha(0.5)
            for offset in [-32, -16, 0, 16, 32]:
                r = 3.5 if offset == 0 else (2.5 if abs(offset) == 16 else 1.8)
                self._draw_star(canvas, cx + offset, y_stars, r)
        else:
            # simple 模式：3 颗星
            canvas.setFillColor(_FAIRY_GOLD)
            canvas.setFillAlpha(0.35)
            for offset in [-16, 0, 16]:
                self._draw_star(canvas, cx + offset, y_stars, 3 if offset == 0 else 2)

        canvas.setFillAlpha(1.0)
        canvas.restoreState()

    def _draw_later_page(self, canvas, doc):
        """后续页面：只有共享元素"""
        self._draw_page_common(canvas, doc)

    @staticmethod
    def _draw_star(canvas, cx: float, cy: float, r: float, points: int = 5):
        """绘制一颗实心小星星"""
        p = canvas.beginPath()
        for i in range(points * 2):
            angle = math.pi / 2 + i * math.pi / points
            radius = r if i % 2 == 0 else r * 0.4
            x = cx + math.cos(angle) * radius
            y = cy + math.sin(angle) * radius
            if i == 0:
                p.moveTo(x, y)
            else:
                p.lineTo(x, y)
        p.close()
        canvas.drawPath(p, fill=1, stroke=0)

    # ================================================================
    #   SECTION BUILDERS
    # ================================================================

    def _add_section_heading(self, text: str, number: str = ""):
        """带粉紫色左侧色条 + 金色小菱形装饰的章节标题"""
        d = Drawing(460, 30)
        # 左侧色条
        bar_w = 4 if self.is_full else 3.5
        d.add(Rect(0, 3, bar_w, 24, fillColor=_PURPLE, strokeColor=None))

        # 金色小菱形
        dm = 4
        diamond_x = 12 if self.is_full else 10
        d.add(
            Polygon(
                points=[diamond_x, 14, diamond_x + dm, 14 + dm, diamond_x + dm * 2, 14, diamond_x + dm, 14 - dm],
                fillColor=_FAIRY_GOLD,
                strokeColor=None,
            )
        )

        # full 模式：菱形后面再加一个小圆点
        text_x = diamond_x + dm * 2 + 6
        if self.is_full:
            d.add(Circle(diamond_x + dm * 2 + 5, 14, 1.5, fillColor=_FAIRY_GOLD_LIGHT, strokeColor=None))
            text_x = diamond_x + dm * 2 + 12

        # 标题文字
        display = f"{number}   {text}" if number else text
        d.add(String(text_x, 8, display, fontName=self.chinese_font, fontSize=14, fillColor=_TEXT_PRIMARY))
        self.story.append(Spacer(1, 0.35 * cm))
        self.story.append(d)
        self.story.append(Spacer(1, 0.2 * cm))

    def _add_title_block(self, root_hash: str, locale: str):
        """标题区：大标题 + 副标题 + 证书编号 + 装饰线"""
        s = _locale_pack(locale)
        title = s["title"]
        subtitle = s["subtitle"]

        self.story.append(Spacer(1, 0.6 * cm))
        self.story.append(Paragraph(title, self.styles["ReportTitle"]))
        self.story.append(Paragraph(subtitle, self.styles["ReportSubtitle"]))

        # full 模式：在副标题下增加一个金色"完整存证"徽章
        if self.is_full:
            badge_text = s["badge_full"]
            badge_w = 220
            d = Drawing(460, 24)
            # 金色胶囊背景
            bx = (460 - badge_w) / 2
            d.add(Rect(bx, 3, badge_w, 18, fillColor=_FAIRY_GOLD, strokeColor=None, rx=9, ry=9))
            d.add(
                String(
                    230,
                    7,
                    badge_text,
                    fontName=self.chinese_font,
                    fontSize=9,
                    fillColor=colors.white,
                    textAnchor="middle",
                )
            )
            self.story.append(d)
            self.story.append(Spacer(1, 0.15 * cm))

        # 证书编号
        cert_no = f"No. {root_hash[:16].upper()}"
        self.story.append(Paragraph(cert_no, self.styles["CertNumber"]))

        # 装饰线：金色菱形 + 粉紫色线
        d = Drawing(460, 14)
        cx = 230
        dm = 5
        d.add(
            Polygon(
                points=[cx, 7 + dm, cx + dm, 7, cx, 7 - dm, cx - dm, 7],
                fillColor=_FAIRY_GOLD,
                strokeColor=None,
            )
        )
        d.add(Line(cx - dm - 5, 7, cx - 80, 7, strokeColor=_PURPLE, strokeWidth=1))
        d.add(Line(cx + dm + 5, 7, cx + 80, 7, strokeColor=_PURPLE, strokeWidth=1))
        d.add(Circle(cx - 83, 7, 1.5, fillColor=_PURPLE_LIGHT, strokeColor=None))
        d.add(Circle(cx + 83, 7, 1.5, fillColor=_PURPLE_LIGHT, strokeColor=None))
        d.add(Line(cx - 88, 7, cx - 110, 7, strokeColor=_PURPLE_LIGHT, strokeWidth=0.4))
        d.add(Line(cx + 88, 7, cx + 110, 7, strokeColor=_PURPLE_LIGHT, strokeWidth=0.4))

        # full 模式：装饰线更长
        if self.is_full:
            d.add(Line(cx - 115, 7, cx - 140, 7, strokeColor=_PURPLE_LIGHT, strokeWidth=0.25))
            d.add(Line(cx + 115, 7, cx + 140, 7, strokeColor=_PURPLE_LIGHT, strokeWidth=0.25))
            d.add(Circle(cx - 143, 7, 1, fillColor=_FAIRY_GOLD_LIGHT, strokeColor=None))
            d.add(Circle(cx + 143, 7, 1, fillColor=_FAIRY_GOLD_LIGHT, strokeColor=None))

        self.story.append(d)
        self.story.append(Spacer(1, 0.35 * cm))

    def _add_summary_bar(self, timestamp_info: Dict, manifest_data: Dict, root_hash: str, locale: str):
        """摘要信息条"""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        file_count = len(manifest_data.get("works", []))
        hash_short = root_hash[:12] + "..." if len(root_hash) > 12 else root_hash

        s = _locale_pack(locale)
        items = [(s["sum_generated"], now_str), (s["sum_files"], str(file_count)), (s["sum_fingerprint"], hash_short)]

        # full 模式：增加"存证等级"列
        if self.is_full:
            items.append((s["sum_level"], s["level_full"]))

        cell_data = []
        for label, value in items:
            cell_data.append(
                Paragraph(
                    f'<font size="8" color="#999999">{label}</font><br/>'
                    f'<font size="10" color="#333333"><b>{value}</b></font>',
                    self.styles["Body"],
                )
            )

        n_cols = len(items)
        col_w = 16.2 * cm / n_cols
        table = Table([cell_data], colWidths=[col_w] * n_cols)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), _PURPLE_BG),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 10),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                    ("LEFTPADDING", (0, 0), (-1, -1), 12),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                    ("LINEAFTER", (0, 0), (-2, -1), 0.5, _PURPLE_LIGHT),
                    ("BOX", (0, 0), (-1, -1), 0.5, _PURPLE_LIGHT),
                ]
            )
        )
        self.story.append(table)
        self.story.append(Spacer(1, 0.25 * cm))

    def _add_author_section(self, manifest_data: Dict, locale: str):
        """作者信息"""
        s = _locale_pack(locale)
        heading = s["author_heading"]
        name_label, insp_label = s["author_name"], s["author_insp"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)

        author_info = manifest_data.get("author")
        if isinstance(author_info, dict) and author_info:
            author_name = author_info.get("name", "N/A")
            inspiration = author_info.get("inspiration") or "-"
        else:
            author_name = manifest_data.get("author_name", "N/A")
            inspiration = manifest_data.get("inspiration", "-")

        data = [
            [
                Paragraph(f'<font color="#666666">{name_label}</font>', self.styles["Label"]),
                Paragraph(f"<b>{author_name}</b>", self.styles["Value"]),
            ],
            [
                Paragraph(f'<font color="#666666">{insp_label}</font>', self.styles["Label"]),
                Paragraph(inspiration, self.styles["Value"]),
            ],
        ]

        table = Table(data, colWidths=[3.8 * cm, 12.4 * cm])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), _PURPLE_BG),
                    ("ALIGN", (0, 0), (-1, -1), "LEFT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("FONTNAME", (0, 0), (-1, -1), self.chinese_font),
                    ("FONTSIZE", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("LINEBELOW", (0, 0), (-1, -2), 0.5, _PURPLE_LIGHT),
                    ("BOX", (0, 0), (-1, -1), 0.5, _PURPLE_LIGHT),
                ]
            )
        )
        self.story.append(table)
        self.story.append(Spacer(1, 0.15 * cm))

    # ================================================================
    #   FULL MODE 专属章节
    # ================================================================

    def _add_preview_section(self, image_paths: List[Path], locale: str):
        """【full 模式专属】作品预览 — 嵌入缩略图"""
        s = _locale_pack(locale)
        heading = s["preview_heading"]
        desc = s["preview_desc"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)
        self.story.append(Paragraph(desc, self.styles["BodyLight"]))
        self.story.append(Spacer(1, 0.2 * cm))

        # 筛选出图片文件
        valid_images: List[Path] = []
        for p in image_paths:
            pp = Path(p) if not isinstance(p, Path) else p
            if pp.exists() and pp.suffix.lower() in _IMAGE_EXTS:
                valid_images.append(pp)

        if not valid_images:
            self.story.append(Paragraph(s["preview_none"], self.styles["BodyLight"]))
            return

        # 最多显示 8 张缩略图（2 行 × 4 列）
        max_preview = 8
        show_images = valid_images[:max_preview]
        remaining = len(valid_images) - max_preview

        # 构建缩略图表格
        thumb_w = 3.6 * cm
        thumb_h = 3.6 * cm
        cols = 4
        rows_data: List[list] = []
        current_row: list = []

        for img_path in show_images:
            try:
                img = Image(str(img_path), width=thumb_w, height=thumb_h, kind="proportional")
                # 包在一个小表格里加边框
                cell_table = Table(
                    [
                        [img],
                        [
                            Paragraph(
                                f'<font size="7" color="#999999">{img_path.name[:18]}</font>', self.styles["BodyCenter"]
                            )
                        ],
                    ],
                    colWidths=[thumb_w + 0.4 * cm],
                )
                cell_table.setStyle(
                    TableStyle(
                        [
                            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                            ("TOPPADDING", (0, 0), (-1, -1), 4),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                            ("BOX", (0, 0), (-1, -1), 0.3, _PURPLE_LIGHT),
                            ("BACKGROUND", (0, 0), (-1, -1), _PURPLE_BG),
                        ]
                    )
                )
                current_row.append(cell_table)
            except Exception:
                current_row.append(Paragraph("", self.styles["Body"]))

            if len(current_row) == cols:
                rows_data.append(current_row)
                current_row = []

        # 填充最后一行
        if current_row:
            while len(current_row) < cols:
                current_row.append(Paragraph("", self.styles["Body"]))
            rows_data.append(current_row)

        if rows_data:
            cell_w = thumb_w + 0.5 * cm
            outer_table = Table(rows_data, colWidths=[cell_w] * cols)
            outer_table.setStyle(
                TableStyle(
                    [
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            self.story.append(outer_table)

        if remaining > 0:
            more_text = s["preview_more"].format(n=remaining)
            self.story.append(Spacer(1, 0.1 * cm))
            self.story.append(
                Paragraph(f'<font color="#999999" size="9">{more_text}</font>', self.styles["BodyCenter"])
            )

        self.story.append(Spacer(1, 0.15 * cm))

    def _add_source_files_section(self, manifest_data: Dict, locale: str):
        """【full 模式专属】源文件存证信息"""
        works = manifest_data.get("works", [])
        source_works = [w for w in works if Path(w.get("file_path", "")).suffix.lower() in _SOURCE_EXTS]

        if not source_works:
            return

        s = _locale_pack(locale)
        heading = s["source_heading"]
        desc = s["source_desc"]
        headers = s["source_headers"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)
        self.story.append(Paragraph(desc, self.styles["BodyLight"]))
        self.story.append(Spacer(1, 0.1 * cm))

        # 源文件表格
        header_cells = [Paragraph(f"<b>{h}</b>", self.styles["Label"]) for h in headers]
        table_data = [header_cells]

        for idx, work in enumerate(source_works, 1):
            fp = Path(work.get("file_path", ""))
            name = fp.stem if fp.stem else work.get("title", "N/A")
            if len(name) > 24:
                name = name[:22] + "..."
            ext = fp.suffix.upper().lstrip(".") or "-"
            hash_str = work.get("file_hash", "N/A")
            hash_display = hash_str[:20] + "..." if len(hash_str) > 20 else hash_str

            table_data.append(
                [
                    Paragraph(str(idx), self.styles["Value"]),
                    Paragraph(name, self.styles["Value"]),
                    Paragraph(
                        f'<font name="Courier" size="9" color="#D4A574"><b>.{ext}</b></font>', self.styles["Value"]
                    ),
                    Paragraph(
                        f'<font name="Courier" size="8.5" color="#9B7AAF">{hash_display}</font>', self.styles["Value"]
                    ),
                ]
            )

        table = Table(table_data, colWidths=[1.0 * cm, 5.4 * cm, 2.0 * cm, 7.8 * cm])
        style_cmds = [
            # 表头金色背景（区分于普通作品清单的紫色表头）
            ("BACKGROUND", (0, 0), (-1, 0), _FAIRY_GOLD),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), self.chinese_font),
            ("FONTSIZE", (0, 0), (-1, 0), 9.5),
            ("ALIGN", (0, 0), (0, -1), "CENTER"),
            ("ALIGN", (2, 0), (2, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("FONTNAME", (0, 1), (-1, -1), self.chinese_font),
            ("FONTSIZE", (0, 1), (-1, -1), 9.5),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("BOX", (0, 0), (-1, -1), 0.5, _FAIRY_GOLD_LIGHT),
            ("LINEBELOW", (0, 0), (-1, -2), 0.5, _BORDER_LIGHT),
        ]
        for i in range(1, len(table_data)):
            if i % 2 == 0:
                style_cmds.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#FDF8F2")))
        table.setStyle(TableStyle(style_cmds))
        self.story.append(table)

        # 源文件证据力说明
        note = s["source_note"]
        self.story.append(Spacer(1, 0.15 * cm))
        note_table = Table(
            [
                [
                    Paragraph(
                        note,
                        ParagraphStyle(
                            "SourceNote",
                            fontSize=9,
                            textColor=_TEXT_SECONDARY,
                            fontName=self.chinese_font,
                            leading=14,
                            leftIndent=8,
                            rightIndent=8,
                        ),
                    )
                ]
            ],
            colWidths=[16.2 * cm],
        )
        note_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FDF8F2")),
                    ("BOX", (0, 0), (-1, -1), 0.5, _FAIRY_GOLD_LIGHT),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ]
            )
        )
        self.story.append(note_table)
        self.story.append(Spacer(1, 0.15 * cm))

    # ================================================================
    #   通用章节（simple + full 共享）
    # ================================================================

    def _add_work_list(self, manifest_data: Dict, locale: str):
        """作品清单"""
        s = _locale_pack(locale)
        heading = s["worklist_heading"]
        headers = s["worklist_headers"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)

        works = manifest_data.get("works", [])
        if not works:
            self.story.append(Paragraph(s["worklist_none"], self.styles["BodyLight"]))
            return

        header_cells = [Paragraph(f"<b>{h}</b>", self.styles["Label"]) for h in headers]
        table_data = [header_cells]

        for idx, work in enumerate(works, 1):
            title = work.get("title", "N/A")
            if len(title) > 28:
                title = title[:26] + "..."
            date_str = work.get("creation_date", "N/A")[:10]
            hash_str = work.get("file_hash", "N/A")
            hash_display = hash_str[:20] + "..." if len(hash_str) > 20 else hash_str

            table_data.append(
                [
                    Paragraph(str(idx), self.styles["Value"]),
                    Paragraph(title, self.styles["Value"]),
                    Paragraph(date_str, self.styles["Value"]),
                    Paragraph(
                        f'<font name="Courier" size="8.5" color="#9B7AAF">{hash_display}</font>', self.styles["Value"]
                    ),
                ]
            )

        table = Table(table_data, colWidths=[1.0 * cm, 5.6 * cm, 2.8 * cm, 6.8 * cm])

        style_cmds = [
            ("BACKGROUND", (0, 0), (-1, 0), _PURPLE),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), self.chinese_font),
            ("FONTSIZE", (0, 0), (-1, 0), 9.5),
            ("ALIGN", (0, 0), (0, -1), "CENTER"),
            ("ALIGN", (2, 0), (2, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("FONTNAME", (0, 1), (-1, -1), self.chinese_font),
            ("FONTSIZE", (0, 1), (-1, -1), 9.5),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("BOX", (0, 0), (-1, -1), 0.5, _PURPLE_LIGHT),
            ("LINEBELOW", (0, 0), (-1, -2), 0.5, _BORDER_LIGHT),
        ]
        for i in range(1, len(table_data)):
            if i % 2 == 0:
                style_cmds.append(("BACKGROUND", (0, i), (-1, i), _PURPLE_BG))
        table.setStyle(TableStyle(style_cmds))
        self.story.append(table)
        self.story.append(Spacer(1, 0.15 * cm))

    def _add_fingerprint_section(self, root_hash: str, manifest_data: Dict, locale: str):
        """数字指纹"""
        s = _locale_pack(locale)
        heading = s["fp_heading"]
        desc = s["fp_desc"]
        if manifest_data.get("timestamp_binding") == "manifest-sha256-v1":
            desc = {
                "zh_CN": "文件根哈希标识本批作品。时间戳目标为包含作者声明及文件哈希的完整清单摘要；不认证作者身份或原创性。",
                "zh_TW": "檔案根雜湊識別本批作品。時間戳記目標為包含作者聲明及檔案雜湊的完整清單摘要；不認證作者身分或原創性。",
                "en_US": "The Merkle root identifies the work files. The timestamp targets the complete manifest digest, including author declarations and file hashes. It does not authenticate identity or originality.",
                "ja_JP": "ルートハッシュは作品ファイルを識別します。タイムスタンプは作者の申告とファイルハッシュを含むマニフェスト全体が対象です。本人性や独創性は認証しません。",
                "ko_KR": "루트 해시는 작품 파일을 식별합니다. 타임스탬프는 작성자 진술과 파일 해시를 포함한 전체 매니페스트가 대상입니다. 신원이나 독창성을 인증하지는 않습니다.",
            }.get(locale, s["fp_desc"])
        root_label, algo_label, count_label = "Merkle Root Hash", s["fp_algo"], s["fp_count"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)
        self.story.append(Paragraph(desc, self.styles["BodyLight"]))
        self.story.append(Spacer(1, 0.15 * cm))

        self.story.append(Paragraph(f"<b>{root_label}:</b>", self.styles["Body"]))
        self.story.append(Paragraph(root_hash, self.styles["HashCode"]))

        file_count = len(manifest_data.get("works", []))
        self.story.append(
            Paragraph(
                f"<b>{algo_label}:</b> SHA-256 + Merkle\u00a0Tree \u00a0\u00a0|\u00a0\u00a0 "
                f"<b>{count_label}:</b> {file_count}",
                self.styles["BodyLight"],
            )
        )
        self.story.append(Spacer(1, 0.15 * cm))

    def _add_timestamp_section(self, timestamp_info: Dict, locale: str):
        """时间戳证明"""
        s = _locale_pack(locale)
        heading = s["ts_heading"]
        labels = {"issuer": s["ts_issuer"], "ts": s["ts_ts"], "hash": s["ts_hash"], "algo": s["ts_algo"]}

        number = self._next_section(locale)
        self._add_section_heading(heading, number)

        issuer = timestamp_info.get("issuer", "N/A")
        ts = timestamp_info.get("timestamp", "N/A")
        hash_val = timestamp_info.get("hash", "N/A")
        if timestamp_info.get("binding") == "manifest-sha256-v1":
            labels["hash"] = "Manifest SHA-256"
        algorithm = timestamp_info.get("algorithm", "SHA-256")

        is_official = "Workshop" not in str(issuer) and issuer != "N/A"

        data = [
            [
                Paragraph(f'<font color="#666666">{labels["issuer"]}</font>', self.styles["Label"]),
                Paragraph(f"<b>{issuer}</b>", self.styles["Value"]),
            ],
            [
                Paragraph(f'<font color="#666666">{labels["ts"]}</font>', self.styles["Label"]),
                Paragraph(str(ts), self.styles["Value"]),
            ],
            [
                Paragraph(f'<font color="#666666">{labels["algo"]}</font>', self.styles["Label"]),
                Paragraph(algorithm, self.styles["Value"]),
            ],
            [
                Paragraph(f'<font color="#666666">{labels["hash"]}</font>', self.styles["Label"]),
                Paragraph(f'<font name="Courier" size="9" color="#9B7AAF">{hash_val}</font>', self.styles["Value"]),
            ],
        ]

        table = Table(data, colWidths=[3.8 * cm, 12.4 * cm])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), _PURPLE_BG),
                    ("ALIGN", (0, 0), (-1, -1), "LEFT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("LINEBELOW", (0, 0), (-1, -2), 0.5, _PURPLE_LIGHT),
                    ("BOX", (0, 0), (-1, -1), 0.5, _PURPLE_LIGHT),
                ]
            )
        )
        self.story.append(table)
        self.story.append(Spacer(1, 0.1 * cm))

        # ── 状态徽章：粉紫色系 ──
        status_text = s["ts_official"] if is_official else s["ts_local"]

        badge_fill = _PURPLE_DEEP if is_official else _PURPLE
        badge_w = 160
        d = Drawing(460, 22)
        d.add(Rect(0, 3, badge_w, 18, fillColor=badge_fill, strokeColor=None, rx=9, ry=9))
        d.add(
            String(
                badge_w / 2,
                7,
                status_text,
                fontName=self.chinese_font,
                fontSize=8.5,
                fillColor=colors.white,
                textAnchor="middle",
            )
        )
        self.story.append(d)
        self.story.append(Spacer(1, 0.2 * cm))

    def _add_verification_section(self, verification_url: str, locale: str):
        """验证二维码"""
        s = _locale_pack(locale)
        heading = s["verify_heading"]
        desc = s["verify_desc"]

        number = self._next_section(locale)
        self._add_section_heading(heading, number)
        self.story.append(Paragraph(desc, self.styles["BodyLight"]))
        self.story.append(Spacer(1, 0.25 * cm))

        try:
            import qrcode

            qr = qrcode.QRCode(version=1, box_size=8, border=3)
            qr.add_data(verification_url)
            qr.make(fit=True)
            qr_img = qr.make_image(fill_color="#9B7AAF", back_color="white")

            img_buffer = io.BytesIO()
            qr_img.save(img_buffer, format="PNG")
            img_buffer.seek(0)

            qr_image = Image(img_buffer, width=4 * cm, height=4 * cm)
            url_para = Paragraph(
                f'<font name="Courier" size="7.5" color="#9B7AAF">{verification_url}</font>', self.styles["BodyCenter"]
            )

            qr_table = Table([[qr_image], [url_para]], colWidths=[5.5 * cm])
            qr_table.setStyle(
                TableStyle(
                    [
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                        ("BACKGROUND", (0, 0), (-1, -1), _PURPLE_BG),
                        ("BOX", (0, 0), (-1, -1), 0.5, _PURPLE_LIGHT),
                    ]
                )
            )
            outer = Table([[qr_table]], colWidths=[16.2 * cm])
            outer.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER")]))
            self.story.append(outer)
        except ImportError:
            logger.warning("qrcode 库未安装，跳过二维码生成")
            self.story.append(
                Paragraph(f'<a href="{verification_url}" color="#9B7AAF">{verification_url}</a>', self.styles["Body"])
            )

        self.story.append(Spacer(1, 0.25 * cm))

    def _add_disclaimer(self, locale: str):
        """法律免责声明"""
        _NW = "Nephele\u00a0Workshop"

        s = _locale_pack(locale)
        heading = s["disc_heading"]
        disclaimer = s["disc_body"].format(NW=_NW)

        # 装饰分隔线
        self.story.append(Spacer(1, 0.15 * cm))

        d = Drawing(460, 10)
        cx = 230
        d.add(Line(cx - 60, 5, cx - 8, 5, strokeColor=_PURPLE_LIGHT, strokeWidth=0.4))
        dm = 4
        d.add(
            Polygon(
                points=[cx, 5 + dm, cx + dm, 5, cx, 5 - dm, cx - dm, 5],
                fillColor=_FAIRY_GOLD_LIGHT,
                strokeColor=None,
            )
        )
        d.add(Line(cx + 8, 5, cx + 60, 5, strokeColor=_PURPLE_LIGHT, strokeWidth=0.4))
        self.story.append(d)
        self.story.append(Spacer(1, 0.2 * cm))

        # Let the disclaimer flow into whatever space remains rather than forcing
        # the whole block onto one page — KeepTogether was bumping the entire
        # disclaimer to a near-empty extra page when it didn't fit as one unit.
        self.story.append(
            Paragraph(
                f'<font color="#999999" size="11">{heading}</font>',
                ParagraphStyle(
                    "DisclaimerHeading",
                    fontSize=11,
                    textColor=_TEXT_TERTIARY,
                    fontName=self.chinese_font,
                    spaceBefore=4,
                    spaceAfter=8,
                ),
            )
        )
        self.story.append(Paragraph(disclaimer, self.styles["Disclaimer"]))
