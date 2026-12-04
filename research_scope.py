"""Shared limits and identity checks for one comparison."""

from unicodedata import category, normalize


MAX_PRODUCTS = 8


def validate_products(products):
    if not isinstance(products, (list, tuple)) or not 2 <= len(products) <= MAX_PRODUCTS:
        raise ValueError(f"每次可比较 2 至 {MAX_PRODUCTS} 款产品。")
    if not all(isinstance(p, str) and p.strip() for p in products):
        raise ValueError("请填写每款产品的名称。")
    names = [p.strip() for p in products]
    if any(len(p) > 120 or any(category(c) in {"Cc", "Zl", "Zp"} for c in p) for p in names):
        raise ValueError("每个产品名请使用一行文字，最多 120 个字符。")
    identities = [" ".join(normalize("NFKC", p).casefold().split()) for p in names]
    if len(set(identities)) != len(names):
        raise ValueError("比较名单中有重复的产品名称。")
    return names
