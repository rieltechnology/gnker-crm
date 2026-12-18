"""Lightweight language detection for chat + mail language labels.

No AI calls, no quota burn: browser language tag first (chat
conversations store it), then script detection (CJK / kana / hangul /
Arabic / Cyrillic / Thai / Hebrew / Devanagari are unambiguous), then
stopword scoring for the Latin-script languages our buyers use.
Weak evidence returns "" (未知语言) rather than guessing a label.

Accuracy boundary: short messages ("OK", "Thanks") and mixed-language
mail can land on 未知语言 or, rarely, a neighbouring Latin language.
The label is a reading aid; translation itself is done by the AI
chain, which detects the source language from the full text.
"""

import re

LANGUAGE_NAMES = {
    "en": "英语",
    "zh": "中文",
    "de": "德语",
    "fr": "法语",
    "es": "西班牙语",
    "it": "意大利语",
    "pt": "葡萄牙语",
    "ar": "阿拉伯语",
    "ja": "日语",
    "ko": "韩语",
    "ru": "俄语",
    "nl": "荷兰语",
    "pl": "波兰语",
    "tr": "土耳其语",
    "vi": "越南语",
    "th": "泰语",
    "id": "印尼语",
    "hi": "印地语",
    "he": "希伯来语",
    "uk": "乌克兰语",
    "sv": "瑞典语",
    "da": "丹麦语",
    "no": "挪威语",
    "fi": "芬兰语",
    "cs": "捷克语",
    "ro": "罗马尼亚语",
    "hu": "匈牙利语",
    "el": "希腊语",
}

# Target-language names for translation prompts (English names read
# most reliably by the models in the chain).
LANGUAGE_ENGLISH_NAMES = {
    "en": "English",
    "zh": "Simplified Chinese",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pt": "Portuguese",
    "ar": "Arabic",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "nl": "Dutch",
    "pl": "Polish",
    "tr": "Turkish",
    "vi": "Vietnamese",
    "th": "Thai",
    "id": "Indonesian",
    "hi": "Hindi",
    "he": "Hebrew",
    "uk": "Ukrainian",
    "sv": "Swedish",
    "da": "Danish",
    "no": "Norwegian",
    "fi": "Finnish",
    "cs": "Czech",
    "ro": "Romanian",
    "hu": "Hungarian",
    "el": "Greek",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SCRIPT_RULES = [
    ("ja", re.compile(r"[\u3040-\u30ff]")),          # hiragana/katakana
    ("ko", re.compile(r"[\uac00-\ud7a3]")),          # hangul
    ("ar", re.compile(r"[\u0600-\u06ff]")),          # arabic
    ("th", re.compile(r"[\u0e00-\u0e7f]")),          # thai
    ("he", re.compile(r"[\u0590-\u05ff]")),          # hebrew
    ("hi", re.compile(r"[\u0900-\u097f]")),          # devanagari
    ("el", re.compile(r"[\u0370-\u03ff]")),          # greek
    ("ru", re.compile(r"[\u0400-\u04ff]")),          # cyrillic
]

_STOPWORDS = {
    "en": "the and for with you your our please thank thanks hello price order quantity need want can could would this that from have are will".split(),
    "de": "der die das und für mit sie ihr wir bitte danke preis bestellung menge möchten können ist sind von den ein eine".split(),
    "fr": "le la les et pour avec vous votre notre merci prix commande quantité nous est sont des une dans sur".split(),
    "es": "el la los las y para con usted su nuestro gracias precio pedido cantidad nosotros es son una en de".split(),
    "it": "il lo la gli e per con voi vostro nostro grazie prezzo ordine quantità noi è sono una di che".split(),
    "pt": "o a os as e para com você seu nosso obrigado preço pedido quantidade nós é são uma em de".split(),
    "nl": "de het een en voor met u uw ons dank prijs bestelling aantal wij is zijn van aan op".split(),
    "pl": "i dla z pan pani nasz dziękuję cena zamówienie ilość my jest są w na do".split(),
    "tr": "ve için ile siz sizin bizim teşekkür fiyat sipariş miktar biz bir bu da de ne".split(),
    "vi": "và cho với bạn của chúng tôi cảm ơn giá đơn hàng số lượng là các một trong".split(),
    "id": "dan untuk dengan anda kami terima kasih harga pesanan jumlah adalah yang di dari ini".split(),
}

# Distinctive characters give a small bonus to their language.
_CHAR_HINTS = {
    "de": "äöüß",
    "fr": "àâçéèêëîïôùû",
    "es": "áéíóúñ¡¿",
    "it": "àèéìòù",
    "pt": "ãõçáéíóú",
    "pl": "ąćęłńóśźż",
    "tr": "çğışöü",
    "vi": "ăâđêôơưáàảãạ",
}


def normalize_tag(tag: str) -> str:
    """'de-DE' / 'en_US' -> 'de' / 'en'; '' when unusable."""
    code = re.split(r"[-_]", (tag or "").strip().lower())[0]
    return code if code in LANGUAGE_NAMES else ""


def contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def detect_from_text(text: str) -> str:
    """Best-effort language code from message text; '' = unknown."""
    text = (text or "").strip()
    if not text:
        return ""
    for code, pattern in _SCRIPT_RULES:
        if len(pattern.findall(text)) >= 2:
            return code
    if len(_CJK_RE.findall(text)) >= 2:
        return "zh"
    words = re.findall(r"[a-zà-ÿąćęłńóśźżçğışöüăâđêôơư]+", text.lower())
    if len(words) < 3:
        return ""
    scores = {}
    word_set = set(words)
    for code, stops in _STOPWORDS.items():
        score = sum(2 for w in stops if w in word_set)
        hints = _CHAR_HINTS.get(code, "")
        if hints and any(ch in text.lower() for ch in hints):
            score += 2
        if score:
            scores[code] = score
    if not scores:
        return ""
    best = max(scores, key=scores.get)
    # Require a clear winner; ties / weak evidence stay unknown.
    ranked = sorted(scores.values(), reverse=True)
    if ranked[0] < 4 or (len(ranked) > 1 and ranked[0] - ranked[1] < 2):
        return ""
    return best


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code or "", "未知语言")


def english_name(code: str) -> str:
    return LANGUAGE_ENGLISH_NAMES.get(code or "", "English")
