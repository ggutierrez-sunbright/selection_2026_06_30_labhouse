"""apple hardware-id -> marketing-name lookup, so ios device_model can cross-match.

the ios gap: an install reports a marketing name ("iPhone17ProMax") while a click UA that
carries a device string reports the hardware identifier ("iPhone18,2"). same phone, no shared
token, so exact/base comparison finds nothing. this table normalizes the identifier onto the
same marketing form the install uses (lowercased, no spaces) so the two line up.

only in-app-browser UAs (Instagram/Facebook) expose the identifier; plain mobile Safari
reports a bare "iPhone" and still yields no device signal - that is unrecoverable here.

identifiers are apple's public, stable model ids. the table is intentionally conservative:
ids we cannot map with confidence (e.g. the newest speculative SKUs) are left out, so they
fall through to no-signal rather than risk a wrong, attribution-flipping match. iPads are
omitted too (negligible click volume, and their marketing strings are not 1:1).

keys and values are already in the normal form fingerprint uses (lower, stripped).
"""

# hardware identifier -> install marketing name (both normalized: lower, no spaces)
APPLE_MODEL_IDS: dict[str, str] = {
    # iPhone 7 / 8 / X (multiple ids per model = different fab/region revisions)
    "iphone9,1": "iphone7",
    "iphone9,4": "iphone7plus",
    "iphone10,1": "iphone8",
    "iphone10,4": "iphone8",
    "iphone10,2": "iphone8plus",
    "iphone10,5": "iphone8plus",
    "iphone10,3": "iphonex",
    "iphone10,6": "iphonex",
    # iPhone XR / XS
    "iphone11,6": "iphonexsmax",
    "iphone11,8": "iphonexr",
    # iPhone 11 / SE 2
    "iphone12,1": "iphone11",
    "iphone12,3": "iphone11pro",
    "iphone12,5": "iphone11promax",
    "iphone12,8": "iphonese2ndgen",
    # iPhone 12
    "iphone13,1": "iphone12mini",
    "iphone13,2": "iphone12",
    "iphone13,3": "iphone12pro",
    "iphone13,4": "iphone12promax",
    # iPhone 13 / SE 3
    "iphone14,2": "iphone13pro",
    "iphone14,3": "iphone13promax",
    "iphone14,4": "iphone13mini",
    "iphone14,5": "iphone13",
    "iphone14,6": "iphonese3rdgen",
    "iphone14,7": "iphone14",
    "iphone14,8": "iphone14plus",
    # iPhone 14
    "iphone15,2": "iphone14pro",
    "iphone15,3": "iphone14promax",
    "iphone15,4": "iphone15",
    "iphone15,5": "iphone15plus",
    # iPhone 15
    "iphone16,1": "iphone15pro",
    "iphone16,2": "iphone15promax",
    # iPhone 16 / 16e
    "iphone17,1": "iphone16pro",
    "iphone17,2": "iphone16promax",
    "iphone17,3": "iphone16",
    "iphone17,4": "iphone16plus",
    "iphone17,5": "iphone16e",
    # iPhone 17 / Air
    "iphone18,1": "iphone17pro",
    "iphone18,2": "iphone17promax",
    "iphone18,3": "iphone17",
    "iphone18,4": "iphoneair",
}


def canonical_model(model: str | None) -> str | None:
    """map an apple hardware id onto its marketing name; pass anything else through.

    install marketing names and android models are not keys, so they return unchanged.
    """
    if model is None:
        return None
    return APPLE_MODEL_IDS.get(model, model)
