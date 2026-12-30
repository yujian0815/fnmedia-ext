#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""封面魔数识别；可选 AES 解密仅在依赖存在时启用。"""
from __future__ import annotations

_MAGIC = (
    (b"\xff\xd8", "image/jpeg"),
    (b"\x89PNG", "image/png"),
    (b"GIF8", "image/gif"),
    (b"RIFF", "image/webp"),
)


def image_kind(buf: bytes) -> str | None:
    for magic, kind in _MAGIC:
        if buf.startswith(magic):
            return kind
    return None


def _strip_pkcs7(buf: bytes) -> bytes:
    if not buf:
        return buf
    pad = buf[-1]
    if 1 <= pad <= 16 and len(buf) >= pad and buf[-pad:] == bytes([pad]) * pad:
        return buf[:-pad]
    return buf


def decode_aes_cbc(raw: bytes, key: bytes, iv: bytes) -> tuple[bytes, str]:
    kind = image_kind(raw)
    if kind:
        return raw, kind
    if not raw or len(raw) % 16 != 0:
        return raw, "image/jpeg"
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception:  # noqa: BLE001 - 仅需 image_kind
        return raw, "image/jpeg"
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = dec.update(raw) + dec.finalize()
    plain = _strip_pkcs7(plain)
    return plain, image_kind(plain) or "image/jpeg"
