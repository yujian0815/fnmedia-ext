"""FPK 开发者证书签名验证器与构建脚本 fail-closed 契约。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "packaging/fpk/verify-signature.py"
BUILD_SH = ROOT / "packaging/fpk/build.sh"
OPENSSL = shutil.which("openssl")
SIGNING_PREFIX = b"FNPACK-SIGNATURE-V1\n"


@unittest.skipUnless(OPENSSL, "需要 openssl 生成测试用自签 RSA 证书")
class FpkSignatureVerifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cert_tmp = tempfile.TemporaryDirectory(prefix="fpk-sign-key-")
        base = Path(cls._cert_tmp.name)
        cls.key = base / "developer.key"
        cls.cert = base / "developer.crt"
        subprocess.run(
            [OPENSSL, "req", "-x509", "-newkey", "rsa:2048",
             "-keyout", str(cls.key), "-out", str(cls.cert),
             "-days", "2", "-nodes", "-subj", "/CN=fpk-signature-test"],
            check=True, capture_output=True)
        der = subprocess.run(
            [OPENSSL, "x509", "-in", str(cls.cert), "-outform", "DER"],
            check=True, capture_output=True).stdout
        cls.fingerprint = hashlib.sha256(der).hexdigest()

    @classmethod
    def tearDownClass(cls):
        cls._cert_tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fpk-sign-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self._seq = 0

    def _build(self, *, tamper=False, extra=False, bad_sig=False,
               drop=(), algorithm="RSA-SHA256"):
        entries = {
            "manifest": b"appname: fnmedia-ext\nversion: 0.0.1\n",
            "app.tgz": b"fake-app-tarball-bytes",
            "cmd/main": b"#!/bin/sh\nexit 0\n",
        }
        checks = {
            "version": 1,
            "hash": "sha256",
            "files": [{"path": p, "sha256": hashlib.sha256(d).hexdigest()}
                      for p, d in sorted(entries.items())],
        }
        checks_raw = json.dumps(checks, separators=(",", ":")).encode("utf-8")
        payload_path = self.tmp / "payload.bin"
        sig_path = self.tmp / "sig.bin"
        payload_path.write_bytes(SIGNING_PREFIX + self.fingerprint.encode()
                                 + b"\n" + checks_raw)
        subprocess.run(
            [OPENSSL, "dgst", "-sha256", "-sign", str(self.key),
             "-out", str(sig_path), str(payload_path)],
            check=True, capture_output=True)
        sig = sig_path.read_bytes()
        if bad_sig:
            sig = bytes([sig[0] ^ 0x01]) + sig[1:]
        sigdoc = {
            "version": 1,
            "algorithm": algorithm,
            "certificate_sha256": self.fingerprint,
            "signature": base64.b64encode(sig).decode("ascii"),
        }
        if tamper:
            entries["manifest"] += b"tampered"
        if extra:
            entries["unlisted.txt"] = b"extra"
        out = dict(entries)
        out["META-INF/checksums.json"] = checks_raw
        out["META-INF/signature.json"] = json.dumps(
            sigdoc, separators=(",", ":")).encode("utf-8")
        out["META-INF/developer.crt"] = self.cert.read_bytes()
        for name in drop:
            out.pop(name, None)
        self._seq += 1
        path = self.tmp / f"pkg-{self._seq}.fpk"
        with tarfile.open(path, "w") as tar:
            for name, data in out.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = 0
                tar.addfile(info, io.BytesIO(data))
        return path

    def _verify(self, path, *extra):
        return subprocess.run(
            [sys.executable, str(VERIFIER), str(path), *extra],
            capture_output=True, text=True)

    def test_valid_signed_package_passes_with_pinned_fingerprint(self):
        path = self._build()
        pinned = ":".join(self.fingerprint[i:i + 2] for i in range(0, 64, 2)).upper()
        result = self._verify(path, "--expected-cert-sha256", pinned)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)
        self.assertIn("RSA-SHA256 签名有效", result.stdout)

    def test_tampered_file_fails(self):
        result = self._verify(self._build(tamper=True))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("哈希不匹配", result.stderr)

    def test_unlisted_file_fails(self):
        result = self._verify(self._build(extra=True))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("未登记文件", result.stderr)

    def test_missing_meta_file_fails(self):
        result = self._verify(self._build(drop=("META-INF/developer.crt",)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("缺少", result.stderr)

    def test_tampered_signature_fails(self):
        result = self._verify(self._build(bad_sig=True))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("签名无效", result.stderr)

    def test_expected_fingerprint_mismatch_fails(self):
        result = self._verify(self._build(),
                              "--expected-cert-sha256", "00" * 32)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("不是期望值", result.stderr)

    def test_unsupported_algorithm_fails(self):
        result = self._verify(self._build(algorithm="ECDSA-SHA256"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("不支持的签名算法", result.stderr)


class BuildScriptSigningContractTests(unittest.TestCase):
    def test_build_fails_closed_on_unknown_cert_status_and_verifies(self):
        text = BUILD_SH.read_text(encoding="utf-8")
        self.assertIn("Developer certificate is ready", text)
        self.assertIn("无法确认开发者证书状态", text)
        self.assertIn("verify-signature.py", text)
        self.assertIn("开发者证书签名校验通过", text)
        self.assertIn("--nosign", text)


if __name__ == "__main__":
    unittest.main()
