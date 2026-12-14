# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""圧縮の実行（HANDOFF-compress.md）のテスト。

OS の API（FSCTL_SET_COMPRESSION など）は FakeBackend で置き換える。FakeBackend は
本物と同じく「開いたハンドル（fd）」に対して状態を変え、圧縮状態は実体 ID ごとに覚える。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from compacter import compressor, confirm
from compacter.actions import (PlanError, apply_plan, plan_digest, purge, purge_candidates, validate_plan)
from compacter.config import Config, FolderRule
from compacter.confirm import items_from_plan
from compacter.fscompress import Backend, Handle
from compacter.plan import build_plan
from compacter.review_gui import manifests

TEXT = b"INFO 2026-01-01 service started, everything is fine\n" * 20000  # 約 1 MB、よく縮む


def write(p: Path, data: bytes, age_days: float = 400) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    return p


class FakeHandle(Handle):
    def __init__(self, fd, path, be):
        super().__init__(fd, path)
        self.be = be

    def _id(self):
        st = self.stat()
        return (st.st_dev, st.st_ino)

    def final_path(self):
        return os.readlink(f"/proc/self/fd/{self.fd}")

    def is_compressed(self):
        if self.be.unknown_state:
            return None
        return self.be.state.get(self._id(), False)

    def set_compressed(self, on):
        self.be.calls.append((str(self.path), on))
        if self.be.before_set:
            self.be.before_set(self)
        if self.be.fail_set:
            raise OSError(self.be.fail_set)
        self.be.state[self._id()] = on


class FakeBackend(Backend):
    name = "fake"
    method = "lznt1"
    label = "テスト用の圧縮"

    def __init__(self):
        super().__init__("")
        self.state = {}
        self.calls = []
        self.fail_set = None
        self.before_set = None
        self.unknown_state = False
        self.free = 10 ** 12
        self.unsupported = None

    def unsupported_reason(self, root):
        return self.unsupported

    def probe(self, path, st=None):
        st = st or os.stat(path, follow_symlinks=False)
        why = super().probe(path, st)
        if why is None and self.state.get((st.st_dev, st.st_ino)):
            why = "既に圧縮されている"
        return why

    def open(self, path):
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        return FakeHandle(fd, Path(path), self)

    def allocated(self, path):
        st = os.stat(path)
        return st.st_size // 3 if self.state.get((st.st_dev, st.st_ino)) else st.st_size

    def free_space(self, path):
        return self.free


class _Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name).resolve()
        self.be = FakeBackend()
        write(self.root / "logs/a.log", TEXT)
        write(self.root / "logs/b.log", TEXT[::-1])
        write(self.root / "work/c.log", TEXT + b"c")  # active（提案しない）。a.log と重複しないよう中身を変える
        self.cfg = Config(default_mode="active", folders=[FolderRule(str(self.root / "logs"), "recommended")])

    def tearDown(self):
        self._td.cleanup()

    def plan(self, **kw):
        return build_plan(self.root, config=kw.pop("config", self.cfg), backend=self.be, **kw)

    def approved_plan(self):
        plan = self.plan()
        for p in plan["proposals"]:
            if p["kind"] == "compress":
                p["approved"] = True
        return plan

    def compress_all(self, plan=None, out=lambda _: None):
        plan = plan or self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        return plan, prep, compressor.run(plan, self.be, prep["targets"], prep["digest"], out=out)


class CompressTest(_Base):

    # ---------------- 提案

    def test_proposal_only_in_recommended(self):
        plan = self.plan()
        cmp_ = [p for p in plan["proposals"] if p["kind"] == "compress"]
        self.assertEqual(len(cmp_), 1)
        p = cmp_[0]
        self.assertEqual((p["action"], p["mode"], p["method"]), ("compress", "recommended", "lznt1"))
        self.assertNotIn("remove", p)
        self.assertIsNone(p.get("keep"))
        self.assertEqual({Path(f["path"]).name for f in p["files"]}, {"a.log", "b.log"})
        self.assertNotIn("work", json.dumps(cmp_))  # active では提案しない
        self.assertEqual(plan["version"], 4)

    def test_no_proposal_when_backend_unsupported(self):
        self.be.unsupported = "テスト: 非対応"
        plan = self.plan()
        self.assertFalse([p for p in plan["proposals"] if p["kind"] == "compress"])
        info = [x for x in plan["info"] if x["kind"] == "compress"]
        self.assertTrue(info and "テスト: 非対応" in info[0]["reason"])

    def test_archive_is_info_only(self):
        cfg = Config(default_mode="active", folders=[FolderRule(str(self.root / "logs"), "archive")])
        plan = self.plan(config=cfg)
        self.assertFalse([p for p in plan["proposals"] if p["kind"] == "compress"])
        self.assertTrue([x for x in plan["info"] if x["kind"] == "compress" and x["mode"] == "archive"])

    def test_excluded_files_have_reasons(self):
        os.link(self.root / "logs/b.log", self.root / "logs/b-link.log")
        write(self.root / "logs/new.log", TEXT + b"1", age_days=1)  # 最近更新された
        write(self.root / "logs/data.sqlite", TEXT + b"2")
        write(self.root / "logs/OneDrive/x.log", TEXT + b"3")
        plan = self.plan()
        files = {Path(f["path"]).name for p in plan["proposals"] if p["kind"] == "compress" for f in p["files"]}
        self.assertEqual(files, {"a.log"})
        reasons = " ".join(x["reason"] for x in plan["info"] if x["kind"] == "compress-skip")
        for word in ("ハードリンク", "更新", "データベース", "同期フォルダ"):
            self.assertIn(word, reasons)

    def test_duplicate_remove_and_keep_are_not_compressed(self):
        write(self.root / "logs/a (1).log", TEXT)
        plan = self.plan()
        dup = [p for p in plan["proposals"] if p["kind"] == "duplicate"]
        self.assertTrue(dup)
        involved = {r["path"] for p in dup for r in p["remove"]} | {p["keep"]["path"] for p in dup}
        cmp_files = {f["path"] for p in plan["proposals"] if p["kind"] == "compress" for f in p["files"]}
        self.assertFalse(involved & cmp_files)
        validate_plan({**plan, "proposals": [{**p, "approved": True} for p in plan["proposals"]]})

    # ---------------- 検証（何も変更する前に拒否する）

    def test_validate_rejects_bad_compress_proposals(self):
        base = self.approved_plan()
        cp = next(p for p in base["proposals"] if p["kind"] == "compress")
        bad = [
            {**cp, "remove": cp["files"]},
            {**cp, "keep": cp["files"][0]},
            {**cp, "mode": "archive"},
            {**cp, "mode": "active"},
            {**cp, "method": "lzx"},
            {**cp, "files": []},
            {**cp, "obvious": True},
            {**cp, "action": "quarantine"},
        ]
        for p in bad:
            with self.subTest(p={k: p[k] for k in ("mode", "method", "action")}), self.assertRaises(PlanError):
                validate_plan({**base, "proposals": [p]})

    def test_compress_file_also_in_duplicate_is_rejected(self):
        plan = self.approved_plan()
        cp = next(p for p in plan["proposals"] if p["kind"] == "compress")
        f = cp["files"][0]
        dup = {"id": "dup-9999", "kind": "duplicate", "action": "quarantine", "approved": True, "risk": "low",
               "reason": "", "remove": [{**f, "hash": "h"}], "keep": {**cp["files"][1], "hash": "h"}}
        with self.assertRaises(PlanError):
            validate_plan({**plan, "proposals": plan["proposals"] + [dup]})

    def test_old_plan_version_rejected(self):
        from compacter.plan import load_plan, save_plan
        plan = self.plan()
        plan["version"] = 3
        save_plan(plan, self.root / "p.json")
        with self.assertRaises(ValueError):
            load_plan(self.root / "p.json")

    def test_approving_only_compress_never_quarantines_links_or_purges(self):
        plan = self.approved_plan()
        self.assertEqual(items_from_plan(plan), [])  # 隔離の確認フローには出ない
        with mock.patch("compacter.actions.move_no_overwrite") as mv, \
             mock.patch("compacter.actions.os.link") as ln, \
             mock.patch("compacter.actions.os.remove") as rm, \
             mock.patch("compacter.actions.os.unlink") as ul:
            m = apply_plan(plan, out=lambda _: None)
            self.assertEqual(m["status"], "nothing")
            self.compress_all(plan)
            mv.assert_not_called(); ln.assert_not_called(); rm.assert_not_called(); ul.assert_not_called()
        self.assertEqual(list((self.root / ".compacter_quarantine").glob("*/manifest.json")), [])

    def test_unknown_action_rejected_before_compress(self):
        plan = self.approved_plan()
        plan["proposals"].append({"id": "x-1", "kind": "compress", "action": "delete", "approved": True,
                                  "files": [], "risk": "low", "reason": ""})
        with self.assertRaises(PlanError):
            compressor.prepare(plan, self.be)
        self.assertEqual(self.be.calls, [])

    # ---------------- 実行

    def test_compress_and_uncompress(self):
        a = self.root / "logs/a.log"
        os.setxattr(a, "user.test", b"keep-me")
        before = os.stat(a)
        plan, prep, log = self.compress_all()
        self.assertEqual(log["status"], "complete")
        self.assertEqual(compressor.summary(log)["done"], 2)
        st = os.stat(a)
        self.assertTrue(self.be.state[(st.st_dev, st.st_ino)])
        # 中身・実体・更新日時・xattr はそのまま
        self.assertEqual(a.read_bytes(), TEXT)
        self.assertEqual((st.st_ino, st.st_size, st.st_mtime), (before.st_ino, before.st_size, before.st_mtime))
        self.assertEqual(os.getxattr(a, "user.test"), b"keep-me")
        # 記録は隔離の manifest とは別の型・場所
        lp = Path(log["log_path"])
        self.assertEqual(lp.name, "compress-log.json")
        self.assertEqual(lp.parent.parent.name, "compress")
        self.assertEqual(manifests(self.root), [])
        n = compressor.uncompress(lp, self.be, out=lambda _: None)
        self.assertEqual(n, 2)
        self.assertFalse(self.be.state[(st.st_dev, st.st_ino)])
        self.assertEqual(a.read_bytes(), TEXT)
        self.assertEqual(compressor.load_log(lp)["files"][0]["status"], "restored")

    def test_purge_refuses_compress_log(self):
        _, _, log = self.compress_all()
        lp = Path(log["log_path"])
        m = json.loads(lp.read_text())
        ok, ng = purge_candidates(m, lp)
        self.assertEqual(ok, [])
        with self.assertRaises(PlanError):
            purge(lp, only={"x"})
        # manifest.json という名前に置き換えられても、記録の型で拒否する
        fake = lp.parent / "manifest.json"
        fake.write_text(lp.read_text())
        self.assertEqual(purge_candidates(json.loads(fake.read_text()), fake)[0], [])
        with self.assertRaises(PlanError):
            purge(fake, only={"x"})
        self.assertTrue((self.root / "logs/a.log").exists())

    def test_targets_changed_after_confirmation(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        with self.assertRaises(PlanError):
            compressor.run(plan, self.be, prep["targets"][:1], prep["digest"])
        t = [dict(x) for x in prep["targets"]]
        t[0]["path"] = str(self.root / "work/c.log")
        with self.assertRaises(PlanError):
            compressor.run(plan, self.be, t, compressor.targets_digest(t))  # 承認していない対象
        with self.assertRaises(PlanError):
            compressor.run(plan, self.be, prep["targets"], prep["digest"], expected_plan_digest="0" * 64)
        self.assertEqual(self.be.calls, [])

    def test_replaced_file_is_not_compressed(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        a = self.root / "logs/a.log"
        os.rename(a, self.root / "logs/a.orig")  # inode の再利用を避けるため元は残す
        write(a, TEXT)
        log = compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        rec = next(r for r in log["files"] if r["path"] == str(a))
        self.assertEqual(rec["status"], "unchanged")
        self.assertNotIn(str(a), [c[0] for c in self.be.calls])

    def test_content_changed_after_prepare_stops(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        first = Path(prep["targets"][0]["path"])
        st = os.stat(first)
        with open(first, "r+b") as f:  # サイズと mtime は同じまま中身だけ変える
            f.write(b"X")
        os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns))
        log = compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        self.assertEqual(log["status"], "stopped")
        self.assertEqual(log["files"][0]["status"], "unchanged")
        self.assertEqual(len(log["files"]), 1)  # 以降は処理しない
        self.assertEqual(self.be.calls, [])

    def test_symlinked_parent_is_refused(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        os.rename(self.root / "logs", self.root / "logs-real")
        os.symlink(self.root / "logs-real", self.root / "logs")
        log = compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        self.assertTrue(all(r["status"] == "unchanged" for r in log["files"]))
        self.assertEqual(self.be.calls, [])

    def test_link_count_change_is_refused(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        os.link(self.root / "logs/a.log", self.root / "elsewhere.log")
        log = compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        rec = next(r for r in log["files"] if r["path"].endswith("a.log"))
        self.assertEqual(rec["status"], "unchanged")
        self.assertIn("ハードリンク", rec["why"])

    def test_failure_stops_and_records(self):
        self.be.fail_set = "ディスクがいっぱい"
        _, prep, log = self.compress_all()
        self.assertEqual(log["status"], "stopped")
        self.assertEqual(log["files"][0]["status"], "unchanged")  # 状態を確かめて、変わっていなければ「変更なし」
        self.assertEqual(len(self.be.calls), 1)
        self.assertEqual(len(log["files"]), 1)

    def test_unknown_state_after_failure_is_needs_check(self):
        def flip(h):
            self.be.unknown_state = True
        self.be.before_set = flip
        self.be.fail_set = "タイムアウト"
        _, _, log = self.compress_all()
        self.assertEqual(log["files"][0]["status"], "needs_check")

    def test_unverifiable_state_is_not_success(self):
        def flip(h):
            self.be.unknown_state = True
        self.be.before_set = flip
        _, _, log = self.compress_all()
        self.assertEqual(log["files"][0]["status"], "needs_check")
        self.assertEqual(log["status"], "stopped")
        self.be.unknown_state = False
        # 要確認の記録は、自動では元に戻さない
        self.assertEqual(compressor.uncompress(Path(log["log_path"]), self.be, out=lambda _: None), 0)

    def test_interrupt_is_recorded(self):
        def boom(h):
            raise KeyboardInterrupt
        self.be.before_set = boom
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        with self.assertRaises(KeyboardInterrupt):
            compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        lp = compressor.logs(self.root)[0]
        log = compressor.load_log(lp)
        self.assertEqual(log["status"], "stopped")
        self.assertEqual(log["files"][0]["status"], "needs_check")
        # 再起動したあとも、読み取りだけで今の状態を確かめられる
        st = compressor.check_log(lp, self.be)
        self.assertTrue(st[0]["same_file"] and st[0]["hash_ok"])

    def test_log_write_failure_changes_nothing(self):
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        with mock.patch("compacter.compressor._write_json", side_effect=OSError("書けない")):
            with self.assertRaises(OSError):
                compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        self.assertEqual(self.be.calls, [])

    def test_management_file_name_collision(self):
        # ユーザーのファイルに compress-log.json という名前があっても、記録はそれを上書きしない
        write(self.root / "logs/compress-log.json", TEXT)
        plan = self.approved_plan()
        prep = compressor.prepare(plan, self.be)
        log = compressor.run(plan, self.be, prep["targets"], prep["digest"], out=lambda _: None)
        self.assertEqual((self.root / "logs/compress-log.json").read_bytes(), TEXT)
        self.assertNotEqual(Path(log["log_path"]), self.root / "logs/compress-log.json")

    def test_uncompress_refuses_other_file_and_low_space(self):
        _, _, log = self.compress_all()
        lp = Path(log["log_path"])
        self.be.free = 0
        self.assertEqual(compressor.uncompress(lp, self.be, out=lambda _: None), 0)
        self.be.free = 10 ** 12
        a = self.root / "logs/a.log"
        os.rename(a, self.root / "logs/a.orig")
        write(a, TEXT)
        self.assertEqual(compressor.uncompress(lp, self.be, out=lambda _: None), 1)  # b.log だけ
        recs = {Path(r["path"]).name: r["status"] for r in compressor.load_log(lp)["files"]}
        self.assertEqual(recs, {"a.log": "done", "b.log": "restored"})

    def test_uncompress_refuses_changed_content(self):
        _, _, log = self.compress_all()
        a = self.root / "logs/a.log"
        st = os.stat(a)
        with open(a, "r+b") as f:
            f.write(b"Z")
        os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns))
        n = compressor.uncompress(Path(log["log_path"]), self.be, only={log["files"][0]["key"]}
                                  if log["files"][0]["path"] == str(a) else {log["files"][1]["key"]}, out=lambda _: None)
        self.assertEqual(n, 0)

    def test_prepare_skips_already_compressed_and_open_failures(self):
        plan = self.approved_plan()
        a = self.root / "logs/a.log"
        st = os.stat(a)
        self.be.state[(st.st_dev, st.st_ino)] = True
        prep = compressor.prepare(plan, self.be)
        self.assertEqual([Path(t["path"]).name for t in prep["targets"]], ["b.log"])
        self.assertIn("既に圧縮", prep["skipped"][0]["why"])


class CompressCliTest(_Base):
    """CLI の compress / uncompress を、確認の入力まで含めて通す（OS の API は FakeBackend）。"""

    def test_cli_compress_and_uncompress(self):
        from compacter.cli import main
        from compacter.plan import save_plan
        plan_path = self.root / "plan.json"
        save_plan(self.approved_plan(), plan_path)
        answers = iter(["yes", "yes", "2"])
        with mock.patch("compacter.fscompress.get_backend", return_value=self.be), \
             mock.patch("builtins.input", lambda _: next(answers)), \
             mock.patch("builtins.print"):
            self.assertEqual(main(["compress", str(plan_path)]), 0)
            lp = compressor.logs(self.root)[0]
            self.assertEqual(compressor.summary(compressor.load_log(lp))["done"], 2)
            answers = iter(["yes"])
            self.assertEqual(main(["uncompress", str(lp)]), 0)
        self.assertEqual(compressor.summary(compressor.load_log(lp))["restored"], 2)

    def test_cli_wrong_count_changes_nothing(self):
        from compacter.cli import main
        from compacter.plan import save_plan
        plan_path = self.root / "plan.json"
        save_plan(self.approved_plan(), plan_path)
        answers = iter(["yes", "yes", "3"])
        with mock.patch("compacter.fscompress.get_backend", return_value=self.be), \
             mock.patch("builtins.input", lambda _: next(answers)), mock.patch("builtins.print"):
            self.assertEqual(main(["compress", str(plan_path)]), 1)
        self.assertEqual(self.be.calls, [])
        self.assertEqual(compressor.logs(self.root), [])

    def test_cli_apply_ignores_compress(self):
        from compacter.cli import main
        from compacter.plan import save_plan
        plan_path = self.root / "plan.json"
        save_plan(self.approved_plan(), plan_path)
        with mock.patch("builtins.input", side_effect=AssertionError("確認は始まらないはず")), \
             mock.patch("builtins.print"):
            self.assertEqual(main(["apply", str(plan_path)]), 1)


@unittest.skipUnless(sys.platform == "win32", "Windows・NTFS の実機でだけ実行する")
class NtfsRealTest(unittest.TestCase):  # pragma: no cover
    """本物の FSCTL_SET_COMPRESSION を使う。使い捨ての一時フォルダ（NTFS）でだけ動かす。"""

    def test_real_ntfs_compress_roundtrip(self):
        from compacter.fscompress import get_backend
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            be = get_backend(root)
            why = be.unsupported_reason(root)
            if why:
                self.skipTest(why)
            write(root / "logs/a.log", TEXT)
            cfg = Config(default_mode="active", folders=[FolderRule(str(root / "logs"), "recommended")])
            plan = build_plan(root, config=cfg, backend=be)
            for p in plan["proposals"]:
                p["approved"] = p["kind"] == "compress"
            prep = compressor.prepare(plan, be)
            self.assertEqual(len(prep["targets"]), 1, prep["skipped"])
            a = root / "logs/a.log"
            before = os.stat(a)
            log = compressor.run(plan, be, prep["targets"], prep["digest"], out=lambda _: None)
            self.assertEqual(log["status"], "complete", log)
            st = os.stat(a)
            self.assertTrue(st.st_file_attributes & 0x800)  # FILE_ATTRIBUTE_COMPRESSED
            self.assertEqual((st.st_ino, st.st_size), (before.st_ino, before.st_size))
            self.assertAlmostEqual(st.st_mtime, before.st_mtime, delta=2)
            self.assertEqual(a.read_bytes(), TEXT)
            self.assertLess(be.allocated(a), before.st_size)
            self.assertEqual(compressor.uncompress(Path(log["log_path"]), be, out=lambda _: None), 1)
            self.assertFalse(os.stat(a).st_file_attributes & 0x800)
            self.assertEqual(a.read_bytes(), TEXT)


class CompressConfirmTest(unittest.TestCase):
    ITEMS = [
        {"key": "k1", "rel": "a.log", "size": 10, "est_saved": 5, "risk": "low", "method": "lznt1", "reason": ""},
        {"key": "k2", "rel": "b.log", "size": 10, "est_saved": 5, "risk": "low", "method": "lznt1", "reason": ""},
    ]

    def flow(self, answers, items=None):
        it = iter(answers)
        return confirm.run_compress([dict(x) for x in (items or self.ITEMS)], ask=lambda _: next(it),
                                    out=lambda _: None)

    def test_light_flow_for_low_risk(self):
        self.assertEqual(len(self.flow(["yes", "yes", "2"])), 2)  # バックアップ → 一覧 → 件数

    def test_aborts(self):
        self.assertEqual(self.flow(["no"]), [])
        self.assertEqual(self.flow(["yes", "no"]), [])
        self.assertEqual(self.flow(["yes", "yes", "3"]), [])

    def test_non_low_risk_is_confirmed_one_by_one(self):
        items = [dict(self.ITEMS[0], risk="medium"), self.ITEMS[1]]
        sel = self.flow(["yes", "yes", "no", "1"], items)
        self.assertEqual([x["key"] for x in sel], ["k2"])

    def test_web_validation(self):
        ok = {"selected": ["k1", "k2"], "backup": True, "list_checked": True, "count": "2"}
        self.assertEqual(len(confirm.validate_compress_confirmation(self.ITEMS, ok)), 2)
        for kw in ({"backup": False}, {"list_checked": False}, {"count": "1"}, {"selected": ["k1", "zz"]},
                   {"selected": []}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                confirm.validate_compress_confirmation(self.ITEMS, {**ok, **kw})


if __name__ == "__main__":
    unittest.main()
