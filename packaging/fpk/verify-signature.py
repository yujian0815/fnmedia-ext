#!/usr/bin/env python3
"""验证 fnOS FPK 的开发者证书签名（fnpack 1.3.3+ / trimpkg v0.27 格式）。

签名输入（RSA-SHA256，PKCS#1 v1.5）：
    b"FNPACK-SIGNATURE-V1\n" + <证书 DER 的 sha256，小写 hex> + b"\n" + checksums.json 原始字节

验证项：
  1. META-INF/signature.json、checksums.json、developer.crt 齐全且格式合法；
  2. signature.json.certificate_sha256 == sha256(developer.crt 的 DER)；
  3. RSA-SHA256 签名对上述签名输入成立；
  4. checksums.json 覆盖的每个文件与包内字节一致，且包内除 META-INF 三件套外
     没有未登记文件，也没有符号链接等非普通文件。

只用 Python 标准库，不调用 fnpack/openssl。

用法：
    packaging/fpk/verify-signature.py dist/fnmedia-ext-1.5.0.fpk
    packaging/fpk/verify-signature.py pkg.fpk --expected-cert-sha256 6d6d...
退出码：0 通过；1 验证失败；2 参数错误。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
import sys
import tarfile
from pathlib import Path

SIGNING_PREFIX = b"FNPACK-SIGNATURE-V1\n"
DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")
RSA_OID = bytes.fromhex("2a864886f70d010101")
META_REQUIRED = (
    "META-INF/signature.json",
    "META-INF/checksums.json",
    "META-INF/developer.crt",
)
META_ALLOWED = set(META_REQUIRED)


class VerifyError(Exception):
    """FPK 签名/完整性验证失败。"""


def _tlv(data: bytes, off: int) -> tuple[int, bytes, int]:
    if off + 2 > len(data):
        raise VerifyError("证书 DER 截断")
    tag = data[off]
    length = data[off + 1]
    off += 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4 or off + n > len(data):
            raise VerifyError("证书 DER 长度非法")
        length = int.from_bytes(data[off:off + n], "big")
        off += n
    if off + length > len(data):
        raise VerifyError("证书 DER 截断")
    return tag, data[off:off + length], off + length


def _pem_to_der(pem: bytes) -> bytes:
    try:
        text = pem.decode("ascii")
    except UnicodeDecodeError as exc:
        raise VerifyError("developer.crt 不是 ASCII PEM") from exc
    match = re.search(
        r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----",
        text, re.S)
    if not match:
        raise VerifyError("developer.crt 缺少 CERTIFICATE PEM 块")
    try:
        return base64.b64decode("".join(match.group(1).split()), validate=True)
    except ValueError as exc:
        raise VerifyError("developer.crt PEM 内容不是合法 base64") from exc


def _rsa_public_key(cert_der: bytes) -> tuple[int, int]:
    tag, cert, end = _tlv(cert_der, 0)
    if tag != 0x30 or end != len(cert_der):
        raise VerifyError("证书 DER 顶层不是完整 SEQUENCE")
    tag, tbs, _ = _tlv(cert, 0)
    if tag != 0x30:
        raise VerifyError("证书 tbsCertificate 非法")
    off = 0
    tag, _value, off = _tlv(tbs, off)
    if tag == 0xA0:  # 可选 [0] version；已消费后仍需跳过 serial..subject 五项
        for _ in range(5):
            _tag, _value, off = _tlv(tbs, off)
    else:  # 无 version 字段时首项即 serialNumber，再跳过其后四项
        for _ in range(4):
            _tag, _value, off = _tlv(tbs, off)
    tag, spki, _ = _tlv(tbs, off)
    if tag != 0x30:
        raise VerifyError("证书 subjectPublicKeyInfo 非法")
    tag, alg, off2 = _tlv(spki, 0)
    tag2, pub, _ = _tlv(spki, off2)
    if tag != 0x30 or tag2 != 0x03:
        raise VerifyError("证书公钥结构非法")
    _tag, oid, _ = _tlv(alg, 0)
    if oid != RSA_OID:
        raise VerifyError("仅支持 RSA 开发者证书")
    if not pub or pub[0] != 0:
        raise VerifyError("证书公钥 BIT STRING 非法")
    tag, rsa, end = _tlv(pub[1:], 0)
    if tag != 0x30 or end != len(pub) - 1:
        raise VerifyError("证书 RSA 公钥非法")
    tag, n_raw, off = _tlv(rsa, 0)
    tag2, e_raw, end = _tlv(rsa, off)
    if tag != 0x02 or tag2 != 0x02 or end != len(rsa):
        raise VerifyError("证书 RSA 公钥字段非法")
    n = int.from_bytes(n_raw, "big")
    e = int.from_bytes(e_raw, "big")
    if n <= 0 or e <= 1:
        raise VerifyError("证书 RSA 公钥数值非法")
    return n, e


def _rsa_verify(n: int, e: int, sig: bytes, payload: bytes) -> None:
    k = (n.bit_length() + 7) // 8
    digest = hashlib.sha256(payload).digest()
    if k < len(DIGEST_INFO_SHA256) + len(digest) + 11:
        raise VerifyError("公钥长度不足以承载 SHA-256 签名")
    if len(sig) != k:
        raise VerifyError("签名长度与公钥不匹配")
    s = int.from_bytes(sig, "big")
    if s >= n:
        raise VerifyError("签名数值越界")
    em = pow(s, e, n).to_bytes(k, "big")
    padding = b"\xff" * (k - len(DIGEST_INFO_SHA256) - len(digest) - 3)
    expected = b"\x00\x01" + padding + b"\x00" + DIGEST_INFO_SHA256 + digest
    if not hmac.compare_digest(em, expected):
        raise VerifyError("RSA-SHA256 签名无效")


def _safe_relpath(path: object) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        return False
    if path.startswith("/") or Path(path).is_absolute():
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _parse_checksums(raw: bytes) -> dict[str, str]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerifyError(f"checksums.json 不是合法 JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise VerifyError("checksums.json 顶层不是对象")
    if doc.get("version") != 1:
        raise VerifyError("checksums.json version 不是 1")
    if doc.get("hash") != "sha256":
        raise VerifyError("checksums.json hash 不是 sha256")
    rows = doc.get("files")
    if not isinstance(rows, list) or not rows:
        raise VerifyError("checksums.json 缺少 files")
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise VerifyError("checksums.json files 项非法")
        rel = row.get("path")
        digest = row.get("sha256")
        if not _safe_relpath(rel):
            raise VerifyError(f"checksums.json 路径非法: {rel!r}")
        assert isinstance(rel, str)
        if rel in out:
            raise VerifyError(f"checksums.json 路径重复: {rel}")
        if rel.startswith("META-INF/"):
            raise VerifyError("checksums.json 不应登记 META-INF/")
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            raise VerifyError(f"checksums.json sha256 格式非法: {rel}")
        out[rel] = digest
    return out


def verify_fpk(path: Path, expected_cert: str | None = None) -> str:
    try:
        tar = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise VerifyError(f"无法读取 FPK: {exc}") from exc
    with tar:
        files: dict[str, tarfile.TarInfo] = {}
        for member in tar.getmembers():
            if member.isdir():
                continue
            if not member.isreg():
                raise VerifyError(f"FPK 含非普通文件: {member.name}")
            if not _safe_relpath(member.name):
                raise VerifyError(f"FPK 路径非法: {member.name}")
            if member.name in files:
                raise VerifyError(f"FPK 路径重复: {member.name}")
            files[member.name] = member
        missing = [name for name in META_REQUIRED if name not in files]
        if missing:
            raise VerifyError("缺少 " + "、".join(missing))
        meta: dict[str, bytes] = {}
        for name in META_REQUIRED:
            stream = tar.extractfile(files[name])
            if stream is None:
                raise VerifyError(f"无法读取 {name}")
            meta[name] = stream.read()
        try:
            sigdoc = json.loads(meta["META-INF/signature.json"].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VerifyError(f"signature.json 不是合法 JSON: {exc}") from exc
        if not isinstance(sigdoc, dict):
            raise VerifyError("signature.json 顶层不是对象")
        if sigdoc.get("version") != 1:
            raise VerifyError("signature.json version 不是 1")
        if sigdoc.get("algorithm") != "RSA-SHA256":
            raise VerifyError(f"不支持的签名算法: {sigdoc.get('algorithm')!r}")
        cert_der = _pem_to_der(meta["META-INF/developer.crt"])
        fingerprint = hashlib.sha256(cert_der).hexdigest()
        declared = sigdoc.get("certificate_sha256")
        if not isinstance(declared, str) or declared.lower() != fingerprint:
            raise VerifyError("signature.json 的 certificate_sha256 与包内证书不一致")
        if expected_cert is not None:
            want = expected_cert.replace(":", "").strip().lower()
            if fingerprint != want:
                raise VerifyError(
                    f"证书指纹不是期望值: 期望 {want}，实际 {fingerprint}")
        try:
            signature = base64.b64decode(sigdoc.get("signature") or "", validate=True)
        except ValueError as exc:
            raise VerifyError("signature.json.signature 不是合法 base64") from exc
        n, e = _rsa_public_key(cert_der)
        payload = (SIGNING_PREFIX + fingerprint.encode("ascii") + b"\n"
                   + meta["META-INF/checksums.json"])
        _rsa_verify(n, e, signature, payload)
        checks = _parse_checksums(meta["META-INF/checksums.json"])
        listed = set(checks)
        present = set(files) - META_ALLOWED
        missing_files = sorted(listed - present)
        if missing_files:
            raise VerifyError("checksums.json 登记的文件缺失: " + ", ".join(missing_files[:5]))
        extra = sorted(present - listed)
        if extra:
            raise VerifyError("包内存在未登记文件: " + ", ".join(extra[:5]))
        for rel, want in checks.items():
            stream = tar.extractfile(files[rel])
            if stream is None:
                raise VerifyError(f"无法读取 {rel}")
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != want:
                raise VerifyError(f"文件哈希不匹配: {rel}")
    return (f"{path.name}: RSA-SHA256 签名有效，证书 SHA256 {fingerprint}，"
            f"{len(checks)} 个文件哈希一致")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证 FPK 开发者证书签名")
    parser.add_argument("fpk", type=Path, help="待验证的 .fpk 文件")
    parser.add_argument(
        "--expected-cert-sha256", default=None,
        help="可选：要求签名证书的 SHA256 指纹（可带冒号，大小写均可）")
    args = parser.parse_args(argv)
    try:
        result = verify_fpk(args.fpk, args.expected_cert_sha256)
    except VerifyError as exc:
        print(f"FAIL: {args.fpk}: {exc}", file=sys.stderr)
        return 1
    print(f"PASS: {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
