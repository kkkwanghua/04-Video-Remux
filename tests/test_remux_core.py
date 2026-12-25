#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
04-Video Remux 核心逻辑与稳定性回归单元测试（纯标准库 unittest）。
"""

import ctypes
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

TOOL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if TOOL_DIR not in sys.path:
    sys.path.insert(0, TOOL_DIR)

import remux_core as core


class TestProbeParsing(unittest.TestCase):
    def test_mxf_multi_mono_and_data_track(self):
        sample = """
Input #0, mxf, from 'A001.mxf':
  Metadata:
    timecode        : 01:00:00:00
  Duration: 00:02:15.40, start: 0.000000, bitrate: 112000 kb/s
  Stream #0:0: Video: h264 (High 4:2:2 Intra), yuv422p10le(tv, bt709), 1920x1080 [SAR 1:1 DAR 16:9], 25 fps
  Stream #0:1: Audio: pcm_s24le, 48000 Hz, mono, s32 (24 bit), 1152 kb/s
  Stream #0:2: Audio: pcm_s24le, 48000 Hz, mono, s32 (24 bit), 1152 kb/s
  Stream #0:3: Audio: pcm_s24le, 48000 Hz, mono, s32 (24 bit), 1152 kb/s
  Stream #0:4: Audio: pcm_s24le, 48000 Hz, mono, s32 (24 bit), 1152 kb/s
  Stream #0:5: Data: none
"""
        info = core.parse_ffmpeg_probe_output(sample)
        self.assertIsNotNone(info)
        self.assertAlmostEqual(info["duration"], 135.4)
        self.assertEqual(info["video_codec"], "h264")
        self.assertEqual((info["width"], info["height"]), (1920, 1080))
        self.assertFalse(info["is_hevc"])
        self.assertEqual(info["video_streams"], 1)
        self.assertEqual(info["audio_streams"], 4)
        self.assertEqual(info["primary_video_idx"], 0)

    def test_mkv_hevc_without_fourcc(self):
        sample = """
Input #0, matroska,webm, from 'sample.mkv':
  Duration: 01:10:05.50, start: 0.000000
  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv), 3840x2160, 23.98 fps
  Stream #0:1: Audio: aac (LC), 48000 Hz, stereo, fltp
"""
        info = core.parse_ffmpeg_probe_output(sample)
        self.assertIsNotNone(info)
        self.assertTrue(info["is_hevc"])
        self.assertIsNone(info["video_tag"])
        self.assertEqual((info["width"], info["height"]), (3840, 2160))

    def test_mov_hev1_and_hvc1_tags(self):
        hev1_sample = """
  Duration: 00:00:10.00
  Stream #0:0[0x1]: Video: hevc (Main) (hev1 / 0x31766568), yuv420p, 1920x1080
"""
        info1 = core.parse_ffmpeg_probe_output(hev1_sample)
        self.assertTrue(info1["is_hevc"])
        self.assertTrue(info1["is_hev1"])
        self.assertEqual(info1["video_tag"], "hev1")

        hvc1_sample = """
  Duration: 00:00:10.00
  Stream #0:0[0x1]: Video: hevc (Main) (hvc1 / 0x31637668), yuv420p, 1920x1080
"""
        info2 = core.parse_ffmpeg_probe_output(hvc1_sample)
        self.assertTrue(info2["is_hevc"])
        self.assertFalse(info2["is_hev1"])
        self.assertEqual(info2["video_tag"], "hvc1")

    def test_uppercase_fourcc_and_attached_pic_skipped(self):
        sample = """
  Duration: 00:01:00.00
  Stream #0:0: Video: mjpeg (Baseline), yuvj420p, 600x600 (attached pic)
  Stream #0:1: Video: h264 (High) (AVC1 / 0x31435641), yuv420p, 1280x720
  Stream #0:2: Audio: aac, 48000 Hz, stereo
"""
        info = core.parse_ffmpeg_probe_output(sample)
        self.assertEqual(info["video_streams"], 1)
        self.assertEqual(info["video_codec"], "h264")
        self.assertEqual(info["video_tag"], "avc1")
        self.assertEqual((info["width"], info["height"]), (1280, 720))
        self.assertEqual(info["primary_video_idx"], 1)

    def test_audio_only_and_invalid(self):
        audio_only = "  Duration: 00:03:00.00\n  Stream #0:0: Audio: pcm_s16le, 48000 Hz, stereo"
        info = core.parse_ffmpeg_probe_output(audio_only)
        self.assertIsNotNone(info)
        self.assertEqual(info["video_streams"], 0)
        self.assertEqual(info["audio_streams"], 1)

        self.assertIsNone(core.parse_ffmpeg_probe_output("Invalid data found when processing input"))


class TestBuildRemuxCmd(unittest.TestCase):
    def test_mov_hevc_hvc1_and_disposition(self):
        cmd = core.build_remux_cmd(
            "/usr/bin/ffmpeg", "/in/a.mkv", "/out/a.remux.mov",
            container="MOV", fix_hev1=True, is_hevc=True, progress_pipe=True,
        )
        self.assertIn("-progress", cmd)
        self.assertIn("pipe:1", cmd)
        self.assertIn("-disposition:a", cmd)
        self.assertIn("-tag:v", cmd)
        self.assertIn("hvc1", cmd)
        self.assertNotIn("faststart", " ".join(cmd))

    def test_mkv_skips_hvc1_and_disposition(self):
        cmd = core.build_remux_cmd(
            "/usr/bin/ffmpeg", "/in/a.mov", "/out/a.remux.mkv",
            container="MKV", fix_hev1=True, is_hevc=True,
        )
        self.assertNotIn("-disposition:a", cmd)
        self.assertNotIn("-tag:v", cmd)
        self.assertIn("matroska", cmd)

    def test_non_hevc_does_not_get_hvc1(self):
        cmd = core.build_remux_cmd(
            "/usr/bin/ffmpeg", "/in/a.mxf", "/out/a.remux.mov",
            container="MOV", fix_hev1=True, is_hevc=False,
        )
        self.assertIn("-disposition:a", cmd)
        self.assertNotIn("-tag:v", cmd)

    def test_audio_only_omits_video_map(self):
        cmd = core.build_remux_cmd(
            "/usr/bin/ffmpeg", "/in/a.mov", "/out/a.remux.mov",
            container="MOV", fix_hev1=True, is_hevc=False, video_streams=0,
        )
        self.assertNotIn("0:v:0", cmd)
        self.assertIn("0:a?", cmd)


class TestFileCollectionAndPlan(unittest.TestCase):
    def test_collect_excludes_dst_hidden_and_temp_files(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src")
            sub = os.path.join(src, "cardA")
            remuxed = os.path.join(src, "remuxed")
            hidden_dir = os.path.join(src, ".Trashes")
            for d in (sub, remuxed, hidden_dir):
                os.makedirs(d)

            wanted1 = os.path.join(src, "clip1.mxf")
            wanted2 = os.path.join(sub, "clip2.mkv")
            ignored = [
                os.path.join(src, "._clip1.mxf"),
                os.path.join(src, "clip1.remux.mov"),
                os.path.join(remuxed, "clip1.mov"),
                os.path.join(hidden_dir, "old.mp4"),
                os.path.join(src, "notes.txt"),
            ]
            for p in [wanted1, wanted2] + ignored:
                with open(p, "wb") as f:
                    f.write(b"x")

            found = core.collect_video_files(src, recursive=True, exclude_dirs=[remuxed])
            self.assertEqual(found, sorted([wanted1, wanted2]))

            found_flat = core.collect_video_files(src, recursive=False, exclude_dirs=[remuxed])
            self.assertEqual(found_flat, [wanted1])

    def test_compute_output_plan_collision_and_same_path(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src")
            dst = os.path.join(td, "dst")
            os.makedirs(os.path.join(src, "A"))
            os.makedirs(os.path.join(src, "B"))
            f1 = os.path.join(src, "A", "clip.mxf")
            f2 = os.path.join(src, "B", "clip.mxf")
            f3 = os.path.join(dst, "same.mov")
            os.makedirs(dst)
            for p in (f1, f2, f3):
                with open(p, "wb") as f:
                    f.write(b"x")

            scan_results = [
                {"iid": "1", "path": f1, "rel": os.path.join("A", "clip.mxf"), "enabled": True},
                {"iid": "2", "path": f2, "rel": os.path.join("B", "clip.mxf"), "enabled": True},
                {"iid": "3", "path": f3, "rel": "same.mov", "enabled": True},
                {"iid": "4", "path": f1, "rel": "disabled.mxf", "enabled": False},
            ]
            plan = core.compute_output_plan(scan_results, dst, "MOV", keep_tree=False)
            self.assertEqual(plan["skipped_filtered"], 1)
            self.assertEqual(len(plan["same_as_source"]), 1)
            self.assertEqual(len(plan["collisions"]), 1)
            self.assertEqual(len(plan["jobs"]), 2)
            out_rels = [j[2] for j in plan["jobs"]]
            self.assertEqual(out_rels, ["clip.mov", "clip_2.mov"])


class TestProgressAndSafeReplace(unittest.TestCase):
    def test_parse_progress_lines(self):
        self.assertEqual(core.parse_progress_line("out_time_us=12500000\n"), ("time_sec", 12.5))
        self.assertEqual(core.parse_progress_line("out_time=00:01:30.500000\n"), ("time_sec", 90.5))
        self.assertEqual(core.parse_progress_line("speed=24.3x\n"), ("speed", "24.3x"))
        self.assertEqual(core.parse_progress_line("progress=continue\n"), ("progress", "continue"))
        self.assertIsNone(core.parse_progress_line("out_time_us=N/A\n"))

    def test_safe_replace_normal_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = os.path.join(td, "a.remux.mov")
            dst = os.path.join(td, "a.mov")
            with open(tmp, "wb") as f:
                f.write(b"new-data")
            with open(dst, "wb") as f:
                f.write(b"old")
            core.safe_replace_file(tmp, dst)
            self.assertFalse(os.path.exists(tmp))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"new-data")

            # 模拟 os.replace 失败但 remove + rename 成功
            with open(tmp, "wb") as f:
                f.write(b"v2-data")
            with mock.patch("os.replace", side_effect=OSError("SMB replace denied")):
                core.safe_replace_file(tmp, dst)
            self.assertFalse(os.path.exists(tmp))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"v2-data")

            # 模拟 replace 和 rename 均失败，回退 copy2；若 copy2 失败则清理半截 dst
            with open(tmp, "wb") as f:
                f.write(b"v3-data")

            def _partial_fail(_src, target):
                with open(target, "wb") as tf:
                    tf.write(b"corrupt")
                raise OSError("disk full")

            with mock.patch("os.replace", side_effect=OSError("no")), \
                 mock.patch("os.rename", side_effect=OSError("EXDEV")), \
                 mock.patch("shutil.copy2", side_effect=_partial_fail):
                with self.assertRaises(OSError):
                    core.safe_replace_file(tmp, dst)
            self.assertFalse(os.path.exists(dst))


class TestPathAndMachoAndFaulthandler(unittest.TestCase):
    def test_is_path_under_no_prefix_trap(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "app")
            sibling = os.path.join(td, "app2")
            os.makedirs(root)
            os.makedirs(sibling)
            inside = os.path.join(root, "bin", "ffmpeg")
            outside = os.path.join(sibling, "ffmpeg")
            self.assertTrue(core.is_path_under(inside, root))
            self.assertFalse(core.is_path_under(outside, root))

    def test_detect_macho_arches_headers(self):
        with tempfile.TemporaryDirectory() as td:
            # arm64 thin
            p_arm = os.path.join(td, "arm_bin")
            with open(p_arm, "wb") as f:
                f.write(struct.pack("<III", 0xfeedfacf, 0x0100000c, 0) + b"\x00" * 52)
            self.assertEqual(core.detect_macho_arches(p_arm), ["arm64"])

            # x86_64 thin
            p_x86 = os.path.join(td, "x86_bin")
            with open(p_x86, "wb") as f:
                f.write(struct.pack("<III", 0xfeedfacf, 0x01000007, 0) + b"\x00" * 52)
            self.assertEqual(core.detect_macho_arches(p_x86), ["x86_64"])

            # universal fat (x86_64 + arm64)
            p_fat = os.path.join(td, "fat_bin")
            with open(p_fat, "wb") as f:
                f.write(struct.pack(">II", 0xcafebabe, 2))
                f.write(struct.pack(">iiIII", 0x01000007, 3, 0, 0, 0))
                f.write(struct.pack(">iiIII", 0x0100000c, 0, 0, 0, 0))
            self.assertEqual(core.detect_macho_arches(p_fat), ["x86_64", "arm64"])

            # non-macho
            p_txt = os.path.join(td, "plain.txt")
            with open(p_txt, "wb") as f:
                f.write(b"hello world")
            self.assertEqual(core.detect_macho_arches(p_txt), [])

    def test_faulthandler_retains_open_file_handle(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = os.path.join(td, "fault.log")
            with mock.patch.object(core, "get_fault_log_path", return_value=log_file):
                core._enable_faulthandler()
                self.assertIsNotNone(core._FAULT_FH)
                self.assertFalse(core._FAULT_FH.closed)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_drop_target_ctypes_signatures(self):
        import drop_target
        objc = drop_target._load()
        self.assertEqual(objc.objc_getProtocol.restype, ctypes.c_void_p)
        self.assertEqual(objc.objc_getProtocol.argtypes, [ctypes.c_char_p])
        proto = objc.objc_getProtocol(b"NSDraggingDestination")
        self.assertTrue(proto)
        cls = drop_target._build_class()
        self.assertTrue(cls)


if __name__ == "__main__":
    unittest.main()
