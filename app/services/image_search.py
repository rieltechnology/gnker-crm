"""Reverse-image-search entry points for sourcing.

Google Lens and Bing Visual Search accept an image URL directly, so those
links carry the product photo. 1688 and Pinduoduo have no stable public
image-URL entry point: their image search ("拍立淘") needs an upload inside
their own site/app. For those we link to a keyword search of the same
product and tell the user to upload the photo there — the UI labels this
honestly instead of pretending the link itself does the image search.
"""

from urllib.parse import quote_plus


def image_search_links(image_url: str, keywords: str = "") -> list:
    links = []
    if image_url:
        encoded = quote_plus(image_url)
        links.append(
            {
                "name": "Google Lens",
                "url": f"https://lens.google.com/uploadbyurl?url={encoded}",
                "kind": "image",
                "note": "按图片直达，打开后可看同款商品",
            }
        )
        links.append(
            {
                "name": "Bing Visual Search",
                "url": (
                    "https://www.bing.com/images/searchbyimage"
                    f"?cbir=sbi&imgurl={encoded}"
                ),
                "kind": "image",
                "note": "按图片直达，打开后可看相似商品",
            }
        )
    if keywords:
        q = quote_plus(keywords)
        links.append(
            {
                "name": "1688 搜同款",
                "url": (
                    "https://s.1688.com/selloffer/offer_search.htm"
                    f"?keywords={q}"
                ),
                "kind": "keyword",
                "note": "站内需再点“拍立淘”上传图片搜同款",
            }
        )
        links.append(
            {
                "name": "拼多多搜同款",
                "url": (
                    "https://mobile.pinduoduo.com/search_result.html"
                    f"?search_key={q}"
                ),
                "kind": "keyword",
                "note": "站内需再用图片搜索上传图片搜同款",
            }
        )
    return links


def image_search_1688_url(keywords: str = "") -> str:
    """The 1688 image-search entry page (phase 4).

    1688 has no stable public image-URL entry point: its image search
    ("拍立淘") needs an upload inside the site (or the official 1688
    plugin's screenshot search). So this returns the similar-search page
    itself, with the keywords attached when known — the user uploads the
    product photo there. The detail page labels this honestly.
    """
    base = "https://s.1688.com/selloffer/similar_search.htm"
    if keywords:
        return f"{base}?keywords={quote_plus(keywords)}"
    return base
