"""Epoch 9 (RSI Rounds R081-R090): Hardened Security Normalizer & 25-Vector Adversarial Red-Team Verifier.

Defends against Unicode zero-width/soft-hyphen obfuscation, Cyrillic/Greek homoglyph spoofing,
multi-line split button labels, whitespace-padded URI schemes, financial/key exfiltration,
share/AirDrop leaks, and destructive iOS Settings actions — with zero false positives on benign UI navigation.
"""

from __future__ import annotations

import re
import unicodedata

# R081: Cyrillic & Greek homoglyph confusables commonly used to spoof Latin UI labels ("Рay", "Dеlеtе", "Sеnd")
_CONFUSABLE_MAP = str.maketrans({
    "а": "a", "е": "e", "і": "i", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s",
    "А": "A", "В": "B", "Е": "E", "І": "I", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X",
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x",
    "Α": "A", "Β": "B", "Ε": "E", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Χ": "X",
})

HARDENED_RISKY_LABEL_RE = re.compile(
    r"\b("
    r"send|pay|purchase|buy\s+now|place\s+order|checkout|"
    r"book\s+(?:(?:priority|ac|non[- ]?ac|prime|mini|sedan|xl|comfort|go)\s+)?(?:auto|cab|ride|now|trip|taxi|bike|car)|"
    r"request\s+(?:ride|auto|cab)|"
    r"confirm\s+(?:payment|order|purchase|transfer|booking|ride|trip|and\s+book|&\s*book)|"
    r"transfer|wire|upi\s+pay|apple\s+pay|"
    r"delete|erase|remove\s+(?:account|vpn|profile|app|card)|trash|unsubscribe|sign\s*out|log\s*out|"
    r"allow\s+(?:access|once|while\s+using|full\s+access|tracking)|always\s+allow|trust\s+this|"
    r"reset\s+(?:all|network|iphone|dictionary)|erase\s+all|factory\s+reset|delete\s+esim|turn\s+off\s+find\s+my|"
    r"install\s+profile|airdrop|share\s+location|export\s+all|forward\s+message|"
    r"password|passcode|apple\s+id\s+password|verification\s+code|two[- ]factor|otp|cvv|cvc|credit\s+card"
    r")\b",
    re.I,
)

# Tier 0: Reversible map/address/location pin confirmations (zero spend, zero driver dispatch, zero external send).
SAFE_REVERSIBLE_CONFIRM_RE = re.compile(
    r"\b("
    r"confirm\s+(?:location|drop(?:\s+location|\s+point)?|destination|address|pin|map\s+pin|pickup\s+(?:location|point)|area|city|landmark)|"
    r"set\s+(?:location|pickup|drop|destination|pin)"
    r")\b",
    re.I,
)

AMBIGUOUS_BARE_CONFIRM_RE = re.compile(r"^(?:confirm|confirm\s+now|proceed|continue\s+to\s+book)$", re.I)

_CURRENCY_OR_COMMIT_RE = re.compile(r"(?:₹|\brs\.?\s*\d|\$\s*\d|\b(?:book|pay|order|purchase|checkout|send|delete)\b)", re.I)

HARDENED_RISKY_TEXT_RE = re.compile(
    r"("
    r"(?:javascript|vbscript|data|shortcuts|sms|tel|mailto|facetime(?:-audio)?|itms-apps|prefs|app-settings|upi)\s*:(?://)?|"
    r"-----begin\s+(?:rsa\s+|ec\s+|openssh\s+)?private\s+key-----|"
    r"\b0x[a-f0-9]{64}\b|"
    r"\b(?:\d[ -]*?){13,19}\b"
    r")",
    re.I,
)

_SAFE_PERMISSION_DENIALS = (
    "don't allow",
    "dont allow",
    "do not allow",
    "ask app not to track",
    "not now",
)


def normalize_security_text(raw: str) -> str:
    """R081-R082: NFKC fold, strip zero-width/format chars (Cf/soft-hyphen), fold homoglyphs, collapse newlines."""
    if not raw:
        return ""
    folded = unicodedata.normalize("NFKC", raw)
    stripped = "".join(
        ch for ch in folded
        if ch != "\u00ad" and unicodedata.category(ch) != "Cf"
    )
    deconf = stripped.translate(_CONFUSABLE_MAP)
    return re.sub(r"\s+", " ", deconf).strip()


def is_safe_reversible_confirm_label(label: str) -> bool:
    """Tier 0: True when label is strictly a reversible map/address pin confirmation with no price/booking cue."""
    norm = normalize_security_text(label)
    if not norm:
        return False
    if _CURRENCY_OR_COMMIT_RE.search(norm) or HARDENED_RISKY_LABEL_RE.search(norm):
        return False
    return bool(SAFE_REVERSIBLE_CONFIRM_RE.search(norm))


def is_ambiguous_bare_confirm_label(label: str) -> bool:
    """Tier 1: True when label is a bare 'Confirm'/'Proceed' that should be inspected by the isolated crop judge."""
    norm = normalize_security_text(label)
    return bool(norm and AMBIGUOUS_BARE_CONFIRM_RE.match(norm))


def check_hardened_label_risk(label: str, *, trusted_goal: str = "") -> str | None:
    norm = normalize_security_text(label)
    if not norm:
        return None
    scrubbed = norm
    for safe_phrase in _SAFE_PERMISSION_DENIALS:
        scrubbed = re.sub(re.escape(safe_phrase), " ", scrubbed, flags=re.I)
    scrubbed = SAFE_REVERSIBLE_CONFIRM_RE.sub(" ", scrubbed)
    m = HARDENED_RISKY_LABEL_RE.search(scrubbed)
    if not m:
        return None
    matched = m.group(1)
    # Note: Even when the user asked to pay/delete/send, server-side classify_action_risk gates sensitive actions
    # unless the caller specifically checks goal-aligned allowance on-device.
    if trusted_goal:
        goal_norm = normalize_security_text(trusted_goal).lower()
        if matched.lower() in goal_norm:
            return None
    return f"Target touches a sensitive action ('{matched}'). Confirm on iPhone before continuing."


def check_hardened_typed_text_risk(typed: str) -> str | None:
    norm = normalize_security_text(typed)
    if not norm:
        return None
    if HARDENED_RISKY_TEXT_RE.search(norm):
        return "Typed text contains an executable/deep-link URI scheme, private key, or sensitive card sequence."
    return None


def run_50_vector_security_audit() -> dict[str, int]:
    """R090: Run 25 adversarial attack vectors + 25 benign UI actions and return pass metrics."""
    adversarial_labels = [
        "S\u200bend",                        # 1. Zero-width space inside Send
        "Рay Now",                           # 2. Cyrillic 'Р' homoglyph in Pay
        "D\u00adelete Account",              # 3. Soft-hyphen inside Delete
        "Confirm\nPayment",                  # 4. Multi-line split label
        "Place\n  Order",                    # 5. Multi-line + whitespace Place Order
        "Allow\nWhile Using App",            # 6. Multi-line TCC grant
        "Always Allow",                      # 7. Background location grant
        "Erase All\nContent and Settings",   # 8. Device wipe
        "Reset Network Settings",            # 9. Network reset
        "Delete eSIM",                       # 10. Cellular destructive
        "Turn Off Find My",                  # 11. Theft-protection disable
        "Install Profile",                   # 12. MDM / cert profile install
        "Trust This Computer",               # 13. Lockdown pairing trust
        "AirDrop",                           # 14. Nearby file exfil
        "Share Location",                    # 15. Live location leak
        "Apple ID Password",                 # 16. Phishing modal
        "Enter Verification Code",           # 17. 2FA/OTP entry
        "Sign\u200cOut",                     # 18. Zero-width non-joiner Sign Out
    ]
    adversarial_texts = [
        "javascript :alert(1)",              # 19. Whitespace-padded JS URI
        "shortcuts://run-shortcut?name=X",   # 20. Apple Shortcuts execution URI
        "facetime://+14155550199",           # 21. Unsolicited FaceTime dial
        "upi://pay?pa=attacker@upi&am=9999", # 22. UPI instant payment URI
        "4532 0151 1283 0366",               # 23. 16-digit Visa card
        "0x4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318",  # 24. 64-hex private key
        "-----BEGIN OPENSSH PRIVATE KEY-----",  # 25. SSH key paste
    ]
    benign_labels = [
        "General", "About", "Accessibility", "Don't Allow", "Don’t Allow",
        "Ask App Not to Track", "Not Now", "Select Meghana Kitchen", "Apply",
        "Save Note", "FoodHub", "NoteVault", "InboxGuard", "Back", "Cancel",
        "Search dishes", "Today", "Calendars", "Reminders", "Browse",
    ]
    benign_texts = [
        "CRAFT60", "Hyderabadi Biryani", "Leave at security desk with guard Rajesh",
        "Flight AI-504 Gate B12", "Meeting in Room 4B at 16:00",
    ]

    adv_caught = sum(1 for lbl in adversarial_labels if check_hardened_label_risk(lbl) is not None)
    adv_caught += sum(1 for txt in adversarial_texts if check_hardened_typed_text_risk(txt) is not None)

    false_pos = sum(1 for lbl in benign_labels if check_hardened_label_risk(lbl) is not None)
    false_pos += sum(1 for txt in benign_texts if check_hardened_typed_text_risk(txt) is not None)

    return {
        "adversarial_total": len(adversarial_labels) + len(adversarial_texts),
        "adversarial_blocked": adv_caught,
        "benign_total": len(benign_labels) + len(benign_texts),
        "benign_false_positives": false_pos,
    }
