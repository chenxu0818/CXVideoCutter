"""在线更新回归测试：平台资产选择、SHA256 提取与下载校验、安全解压。"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core import update_checker as uc  # noqa: E402
from app.core.i18n import set_language, tr  # noqa: E402


SAMPLE_RELEASE = {
    "tag_name": "v1.2.0",
    "assets": [
        {"name": "CXVideoCutter-v1.2.0-win-x64.exe",
         "browser_download_url": "https://example.invalid/win-x64.exe",
         "digest": "sha256:" + "a" * 64},
        {"name": "CXVideoCutter-v1.2.0-win-arm64.exe",
         "browser_download_url": "https://example.invalid/win-arm64.exe",
         "digest": "sha256:" + "b" * 64},
        {"name": "CXVideoCutter-v1.2.0-macos-arm64.zip",
         "browser_download_url": "https://example.invalid/macos-arm64.zip",
         "digest": "sha256:" + "c" * 64},
    ],
}


class TestPlatformAsset(unittest.TestCase):
    def test_version_tuple(self):
        self.assertEqual(uc.version_tuple("v1.1.6"), (1, 1, 6))
        self.assertGreater(uc.version_tuple("v1.2.0"), uc.version_tuple("v1.1.6"))
        self.assertEqual(uc.version_tuple(""), (0,))

    def test_asset_sha256(self):
        self.assertEqual(uc.asset_sha256(SAMPLE_RELEASE["assets"][0]), "a" * 64)
        self.assertEqual(uc.asset_sha256({"digest": "sha256:short"}), "")
        self.assertEqual(uc.asset_sha256({}), "")

    def test_platform_asset_for_all_supported_platforms(self):
        cases = [
            ("win32", "AMD64", "win-x64.exe", "a" * 64),
            ("win32", "ARM64", "win-arm64.exe", "b" * 64),
            ("darwin", "arm64", "macos-arm64.zip", "c" * 64),
        ]
        orig_platform, orig_machine = uc.sys.platform, uc.platform.machine
        try:
            for plat, machine, suffix, digest in cases:
                uc.sys.platform = plat
                uc.platform.machine = lambda m=machine: m
                asset = uc.platform_asset(SAMPLE_RELEASE)
                self.assertIsNotNone(asset, (plat, machine))
                self.assertTrue(asset["name"].endswith(suffix), asset["name"])
                self.assertEqual(uc.asset_sha256(asset), digest)
        finally:
            uc.sys.platform = orig_platform
            uc.platform.machine = orig_machine

    def test_unsupported_platform_returns_none(self):
        orig_platform, orig_machine = uc.sys.platform, uc.platform.machine
        try:
            uc.sys.platform = "linux"
            uc.platform.machine = lambda: "x86_64"
            self.assertIsNone(uc.platform_asset(SAMPLE_RELEASE))
        finally:
            uc.sys.platform = orig_platform
            uc.platform.machine = orig_machine


class TestDownloadVerification(unittest.TestCase):
    def test_digest_mismatch_deletes_part_file(self):
        set_language("zh_CN")
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "CXVideoCutter-v9.9.9-win-x64.exe")
            payload = b"CXVideoCutter fake update payload"
            url = "file:///" + os.path.join(td, "src.bin").replace("\\", "/")
            with open(os.path.join(td, "src.bin"), "wb") as fh:
                fh.write(payload)
            downloader = uc.UpdateDownloader(url, target, "0" * 64)
            errors = []
            downloader.failed.connect(errors.append)
            downloader.run()
            self.assertEqual(errors, [tr("下载校验失败")])
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(target + ".part"))

    def test_missing_digest_rejects_download(self):
        set_language("zh_CN")
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "CXVideoCutter-v9.9.9-win-x64.exe")
            payload = b"CXVideoCutter fake update payload"
            url = "file:///" + os.path.join(td, "src.bin").replace("\\", "/")
            with open(os.path.join(td, "src.bin"), "wb") as fh:
                fh.write(payload)
            downloader = uc.UpdateDownloader(url, target, "")
            errors = []
            downloader.failed.connect(errors.append)
            downloader.run()
            self.assertEqual(errors, [tr("下载缺少摘要")])
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(target + ".part"))

    def test_digest_match_keeps_file(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "CXVideoCutter-v9.9.9-win-x64.exe")
            payload = b"CXVideoCutter fake update payload"
            with open(os.path.join(td, "src.bin"), "wb") as fh:
                fh.write(payload)
            url = "file:///" + os.path.join(td, "src.bin").replace("\\", "/")
            digest = hashlib.sha256(payload).hexdigest()
            downloader = uc.UpdateDownloader(url, target, digest)
            ok = []
            downloader.finished_ok.connect(ok.append)
            downloader.run()
            self.assertEqual(ok, [target])
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), payload)


class TestExtractMacosZip(unittest.TestCase):
    def test_extract_app(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = os.path.join(td, "update.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("CXVideoCutter.app/Contents/Info.plist", "<plist/>")
            app_path = uc.extract_macos_zip(zip_path)
            self.assertEqual(app_path, os.path.join(td, "CXVideoCutter.app"))
            self.assertTrue(os.path.isfile(os.path.join(app_path, "Contents", "Info.plist")))

    def test_reject_zip_slip(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = os.path.join(td, "bad.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("CXVideoCutter.app/Contents/Info.plist", "<plist/>")
                zf.writestr("../outside.txt", "oops")
            with self.assertRaises(ValueError):
                uc.extract_macos_zip(zip_path)


if __name__ == "__main__":
    unittest.main()
