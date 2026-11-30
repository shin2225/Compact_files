# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""一時ディレクトリに作ったダミーファイルだけを使うテスト。"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from compacter import confirm
from unittest import mock

from compacter.actions import (PlanError, apply_plan, item_key, load_manifest, manifest_digest, move_no_overwrite,
                               plan_digest, purge, purge_candidates, purge_key, undo, validate_plan)
from compacter.config import Config, FolderRule, dumps, load_config, save_config
from compacter.confirm import items_from_plan
from compacter.review import bulk_obvious
from compacter.plan import build_plan
from compacter.review import interactive_review


def write(p: Path, data: bytes, age_hours: float = 48) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    t = time.time() - age_hours * 3600
    os.utime(p, (t, t))
    return p


class CompacterTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name).resolve()
        big = os.urandom(300_000)
        write(self.root / "photos/IMG_001.jpg", big)
        write(self.root / "photos/IMG_001 (1).jpg", big)
        write(self.root / "other/deep/IMG_001.jpg", big)
        # 先頭と末尾は同じで中央だけ違う → 部分ハッシュでは区別できず、全体ハッシュで区別される
        mid = bytearray(big)
        mid[150_000] ^= 0xFF
        write(self.root / "photos/IMG_002.jpg", bytes(mid))
        write(self.root / "a.tmp", b"tmp")
        write(self.root / ".DS_Store", b"x")
        write(self.root / "pkg/__pycache__/m.cpython-313.pyc", b"pyc")
        write(self.root / "pkg/__init__.py", b"")
        write(self.root / "notes.txt.swp", b"swap", age_hours=0.1)  # 最近更新された
        write(self.root / ".git/objects/zz", big)  # VCS 内は対象外

    def tearDown(self):
        self._td.cleanup()

    def plan(self, **kw):
        return build_plan(self.root, **kw)

    def test_duplicates(self):
        dups = [p for p in self.plan()["proposals"] if p["kind"] == "duplicate"]
        self.assertEqual(len(dups), 1)
        d = dups[0]
        self.assertEqual(Path(d["keep"]["path"]), self.root / "photos/IMG_001.jpg")
        removed = {Path(r["path"]) for r in d["remove"]}
        self.assertEqual(removed, {self.root / "photos/IMG_001 (1).jpg",
                                   self.root / "other/deep/IMG_001.jpg"})
        self.assertEqual(d["bytes_saved"], 600_000)

    def test_prefer(self):
        d = [p for p in self.plan(prefer=[self.root / "other"])["proposals"]
             if p["kind"] == "duplicate"][0]
        self.assertEqual(Path(d["keep"]["path"]), self.root / "other/deep/IMG_001.jpg")

    def test_hardlinks_not_duplicates(self):
        os.link(self.root / "photos/IMG_002.jpg", self.root / "photos/IMG_002_link.jpg")
        dups = [p for p in self.plan()["proposals"] if p["kind"] == "duplicate"]
        self.assertEqual(len(dups), 1)  # ハードリンクは容量が減らないため提案しない

    def test_junk(self):
        junk = {Path(p["remove"][0]["path"]).name: p for p in self.plan()["proposals"]
                if p["kind"] == "junk"}
        self.assertIn("a.tmp", junk)
        self.assertIn(".DS_Store", junk)
        self.assertIn("m.cpython-313.pyc", junk)
        self.assertNotIn("__init__.py", junk)
        self.assertEqual(junk["notes.txt.swp"]["risk"], "high")  # medium から1段上がる

    def test_scan_is_read_only(self):
        before = sorted(p for p in self.root.rglob("*"))
        self.plan()
        self.assertEqual(before, sorted(p for p in self.root.rglob("*")))

    def test_review_apply_undo(self):
        plan = self.plan()
        answers = iter(["y"] * 100)
        interactive_review(plan, ask=lambda _: next(answers), out=lambda _: None)
        target = self.root / "photos/IMG_001 (1).jpg"

        m = apply_plan(plan, dry_run=True, out=lambda _: None)
        self.assertTrue(target.exists())  # dry-run は何もしない
        self.assertTrue(m["moved"])

        m = apply_plan(plan, out=lambda _: None)
        self.assertFalse(target.exists())
        self.assertTrue((self.root / "photos/IMG_001.jpg").exists())  # 残すファイルは残る
        self.assertEqual(m["skipped"], [])

        restored = undo(Path(m["manifest_path"]), out=lambda _: None)
        self.assertEqual(restored, len(m["moved"]))
        self.assertTrue(target.exists())

    def test_skip_if_changed_after_scan(self):
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = True
        changed = self.root / "photos/IMG_001 (1).jpg"
        changed.write_bytes(b"edited")
        m = apply_plan(plan, out=lambda _: None)
        self.assertTrue(changed.exists())
        self.assertIn(str(changed), [s["path"] for s in m["skipped"]])

    def test_skip_all_if_keep_missing(self):
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = p["kind"] == "duplicate"
        (self.root / "photos/IMG_001.jpg").unlink()
        m = apply_plan(plan, out=lambda _: None)
        self.assertEqual(m["moved"], [])  # 残すファイルが消えたら、どれも処理しない


    def _quarantined(self):
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = True
        m = apply_plan(plan, out=lambda _: None)
        return plan, Path(m["manifest_path"])

    def test_purge_refuses_if_keep_gone(self):
        _, mpath = self._quarantined()
        (self.root / "photos/IMG_001.jpg").unlink()  # 残すはずのファイルが消えた
        ok, ng = purge_candidates(load_manifest(mpath), mpath)
        dup_ng = [x for x in ng if x["kind"] == "duplicate"]
        self.assertEqual(len(dup_ng), 2)  # 唯一のコピーかもしれないので消さない
        self.assertFalse(any(x["kind"] == "duplicate" for x in ok))

    def test_purge_deletes_only_selected(self):
        _, mpath = self._quarantined()
        ok, _ = purge_candidates(load_manifest(mpath), mpath)
        target = ok[0]["to"]
        self.assertEqual(purge(mpath, only={target}, out=lambda _: None), 0)  # パスだけのキーは受け付けない
        self.assertEqual(purge(mpath, only={purge_key(ok[0])}, out=lambda _: None), 1)
        self.assertFalse(Path(target).exists())
        ok2, _ = purge_candidates(load_manifest(mpath), mpath)
        self.assertEqual(len(ok2), len(ok) - 1)

    # --- モード ---
    def cfg(self, *rules, default="active"):
        return Config(default_mode=default, folders=[FolderRule(str(self.root / p), m) for p, m in rules])

    def test_backup_like_duplicates_are_info_only(self):
        big = (self.root / "photos/IMG_001.jpg").read_bytes()
        write(self.root / "backup/IMG_001.jpg", big)
        plan = self.plan()
        dup_files = {r["path"] for p in plan["proposals"] if p["kind"] == "duplicate" for r in p["remove"]}
        self.assertFalse(any("backup" in f for f in dup_files))
        self.assertTrue(any(x["kind"] == "duplicate-keep-both" for x in plan["info"]))

    def test_cross_mode_duplicates_keep_both(self):
        plan = self.plan(config=self.cfg(("other", "archive")))
        self.assertTrue(any(x["kind"] == "duplicate-cross-mode" for x in plan["info"]))
        dups = [p for p in plan["proposals"] if p["kind"] == "duplicate"]
        # archive 側（other/）は消さない。active 側の中の重複（IMG_001 (1).jpg）だけが提案される
        removed = {Path(r["path"]) for p in dups for r in p["remove"]}
        self.assertEqual(removed, {self.root / "photos/IMG_001 (1).jpg"})
        self.assertEqual(Path(dups[0]["keep"]["path"]), self.root / "photos/IMG_001.jpg")

    def test_archive_links_and_undo(self):
        a = self.root / "arch"
        big = os.urandom(50_000)
        write(a / "2024/x.bin", big)
        write(a / "2025/x.bin", big)
        plan = self.plan(config=self.cfg(("arch", "archive")))
        d = [p for p in plan["proposals"] if p["kind"] == "duplicate" and p["mode"] == "archive"]
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["action"], "link")
        d[0]["approved"] = True
        m = apply_plan(plan, out=lambda _: None)
        self.assertTrue(os.path.samefile(a / "2024/x.bin", a / "2025/x.bin"))  # パスは両方残る
        self.assertFalse(os.access(a / "2024/x.bin", os.W_OK) and os.geteuid() != 0)
        self.assertEqual(undo(Path(m["manifest_path"]), out=lambda _: None), 1)
        self.assertFalse(os.path.samefile(a / "2024/x.bin", a / "2025/x.bin"))
        self.assertEqual((a / "2025/x.bin").read_bytes(), big)

    def test_compress_estimate_only_outside_active(self):
        write(self.root / "logs/app.log", b"INFO hello world\n" * 20000, age_hours=24 * 400)
        self.assertFalse([x for x in self.plan()["info"] if x["kind"] == "compress"])
        plan = self.plan(config=self.cfg(("logs", "recommended")))
        c = [x for x in plan["info"] if x["kind"] == "compress"]
        self.assertEqual(len(c), 1)
        self.assertGreater(c[0]["bytes_saved_est"], 0)

    def test_large_files_sorted(self):
        sizes = [f["size"] for f in self.plan()["large_files"]]
        self.assertEqual(sizes, sorted(sizes, reverse=True))

    def test_proposals_sorted_by_savings(self):
        saved = [p["bytes_saved"] for p in self.plan()["proposals"]]
        self.assertEqual(saved, sorted(saved, reverse=True))

    def test_bulk_obvious(self):
        plan = self.plan()
        n = bulk_obvious(plan, ask=lambda _: "yes", out=lambda _: None)
        approved = [p for p in plan["proposals"] if p.get("approved")]
        self.assertEqual(n, len(approved))
        self.assertTrue(all(p["obvious"] and p["risk"] == "low" for p in approved))
        self.assertNotIn("notes.txt.swp", [Path(p["remove"][0]["path"]).name for p in approved])

    # --- レビュー Issue #1 の P0 ---
    def approved_dup_plan(self):
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = p["kind"] == "duplicate"
        return plan

    def test_unknown_action_rejected_before_any_change(self):
        for mutate in (lambda p: p.update(action="compress"), lambda p: p.pop("action"),
                       lambda p: p.update(obvious=True), lambda p: p.update(keep=None)):
            plan = self.approved_dup_plan()
            mutate(next(p for p in plan["proposals"] if p["kind"] == "duplicate"))
            with self.subTest(), self.assertRaises(PlanError):
                apply_plan(plan, out=lambda _: None)
            self.assertTrue((self.root / "photos/IMG_001 (1).jpg").exists())
            self.assertFalse((self.root / ".compacter_quarantine").exists())

    def test_same_file_in_two_proposals_rejected(self):
        plan = self.approved_dup_plan()
        d = next(p for p in plan["proposals"] if p["kind"] == "duplicate")
        plan["proposals"].append({**d, "id": "dup-9999"})
        with self.assertRaises(PlanError):
            validate_plan(plan)

    def test_keep_removed_elsewhere_rejected(self):
        plan = self.approved_dup_plan()
        d = next(p for p in plan["proposals"] if p["kind"] == "duplicate")
        plan["proposals"].append({"id": "junk-9999", "kind": "junk", "action": "quarantine", "approved": True,
                                  "remove": [d["keep"]], "keep": None, "reason": "", "risk": "low", "bytes_saved": 0})
        with self.assertRaises(PlanError):
            validate_plan(plan)

    def test_plan_changed_after_confirmation_rejected(self):
        plan = self.approved_dup_plan()
        digest = plan_digest(plan)
        plan["proposals"][-1]["approved"] = True  # 別の画面で承認が変わった
        with self.assertRaises(PlanError):
            apply_plan(plan, expected_digest=digest, out=lambda _: None)

    def test_only_uses_item_key(self):
        plan = self.approved_dup_plan()
        d = next(p for p in plan["proposals"] if p["kind"] == "duplicate")
        path = d["remove"][0]["path"]
        m = apply_plan(plan, only={path}, out=lambda _: None)  # パスだけのキーは受け付けない
        self.assertEqual(m["moved"], [])
        m = apply_plan(plan, only={item_key(d["id"], "quarantine", path)}, out=lambda _: None)
        self.assertEqual([x["from"] for x in m["moved"]], [path])

    def test_replaced_file_with_same_size_and_mtime_is_skipped(self):
        plan = self.approved_dup_plan()
        target = self.root / "photos/IMG_001 (1).jpg"
        st = os.stat(target)
        data = target.read_bytes()
        target.rename(self.root / "old_inode_keeper")  # 元の inode を生かしたままにして番号の使い回しを防ぐ
        target.write_bytes(data)  # 中身・サイズ・mtime は同じで、実体（inode）だけが違う
        os.utime(target, (st.st_atime, st.st_mtime))
        m = apply_plan(plan, out=lambda _: None)
        self.assertTrue(target.exists())
        self.assertIn("別の実体", next(s["why"] for s in m["skipped"] if s["path"] == str(target)))

    def test_symlinked_parent_is_skipped(self):
        real = self.root / "real"
        write(real / "x.tmp", b"tmp")
        (self.root / "linkdir").symlink_to(real, target_is_directory=True)
        plan = self.plan()
        p0 = next(p for p in plan["proposals"] if p["remove"][0]["path"] == str(real / "x.tmp"))
        p0["approved"] = True  # real/x.tmp の提案だけを承認し、パスをリンク経由に書き換える
        bad = str(self.root / "linkdir/x.tmp")
        p0["remove"][0] = {**p0["remove"][0], "path": bad}
        m = apply_plan(plan, out=lambda _: None)
        self.assertIn(bad, [s["path"] for s in m["skipped"]])
        self.assertTrue((real / "x.tmp").exists())

    def test_manifest_written_before_changes(self):
        import compacter.actions as act
        plan = self.approved_dup_plan()
        orig = act._write_json
        act._write_json = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
        try:
            with self.assertRaises(OSError):
                apply_plan(plan, out=lambda _: None)
        finally:
            act._write_json = orig
        self.assertTrue((self.root / "photos/IMG_001 (1).jpg").exists())  # 何も動いていない

    def test_manifest_records_status_and_identity(self):
        _, mpath = self._quarantined()
        m = load_manifest(mpath)
        self.assertEqual(m["status"], "complete")
        self.assertTrue(all(x["status"] == "done" and x["to_ino"] and x["hash"] for x in m["moved"]))

    def test_purge_refuses_legacy_manifest(self):
        _, mpath = self._quarantined()
        m = load_manifest(mpath)
        m.pop("version")
        mpath.write_text(json.dumps(m), encoding="utf-8")
        ok, ng = purge_candidates(load_manifest(mpath), mpath)
        self.assertEqual(ok, [])
        self.assertTrue(ng)

    def test_purge_refuses_path_outside_quarantine(self):
        _, mpath = self._quarantined()
        m = load_manifest(mpath)
        victim = self.root / "photos/IMG_001.jpg"
        m["moved"][0]["to"] = str(victim)  # manifest が書き換えられて、隔離先の外を指す
        mpath.write_text(json.dumps(m), encoding="utf-8")
        ok, ng = purge_candidates(load_manifest(mpath), mpath)
        self.assertNotIn(str(victim), [x["to"] for x in ok])
        purge(mpath, only={str(victim)}, out=lambda _: None)
        self.assertTrue(victim.exists())

    def test_purge_refuses_replaced_quarantined_file(self):
        _, mpath = self._quarantined()
        m = load_manifest(mpath)
        q = Path(m["moved"][0]["to"])
        data = q.read_bytes()
        q.rename(q.with_name("old_inode_keeper"))
        q.write_bytes(data)  # 同じ内容でも、隔離したときの実体ではない
        ok, ng = purge_candidates(load_manifest(mpath), mpath)
        self.assertNotIn(str(q), [x["to"] for x in ok])

    def test_backup_advice_has_no_restore_point_as_backup(self):
        self.assertIn("代わりになりません", confirm.BACKUP_ADVICE)

    # --- 再レビューの P0 と受け入れテスト ---
    def _junk_plan_for(self, path: Path) -> dict:
        """path だけを対象にした不要ファイルの提案（承認済み）を作る。"""
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = False
        st = os.stat(path)
        plan["proposals"].append({
            "id": "junk-test", "kind": "junk", "action": "quarantine", "rule": "temp", "mode": "active",
            "remove": [{"path": str(path), "size": st.st_size, "mtime": st.st_mtime, "dev": st.st_dev, "ino": st.st_ino}],
            "keep": None, "reason": "test", "risk": "low", "bytes_saved": st.st_size, "obvious": True, "approved": True})
        return plan

    def test_management_file_name_collision(self):
        for name in ("manifest.json", "manifest.json.tmp-write", ".manifest.json.abc.tmp"):
            with self.subTest(name=name):
                f = write(self.root / name, b"precious data " + name.encode())
                m = apply_plan(self._junk_plan_for(f), out=lambda _: None)
                rec = m["moved"][0]
                self.assertEqual(rec["status"], "done")
                self.assertEqual(Path(rec["to"]).read_bytes(), b"precious data " + name.encode())
                self.assertNotEqual(Path(rec["to"]), Path(m["manifest_path"]))
                load_manifest(Path(m["manifest_path"]))  # manifest も壊れていない

    def test_move_no_overwrite(self):
        a, b = write(self.root / "ma", b"A"), write(self.root / "mb", b"B")
        with self.assertRaises(FileExistsError):
            move_no_overwrite(a, b)
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b"A", b"B"))

    def test_link_failure_does_not_remove_other_file(self):
        a = self.root / "arch"
        big = os.urandom(50_000)
        write(a / "2024/x.bin", big)
        write(a / "2025/x.bin", big)
        plan = self.plan(config=Config(folders=[FolderRule(str(a), "archive")]))
        d = next(p for p in plan["proposals"] if p.get("action") == "link")
        d["approved"] = True
        orig_path = Path(d["remove"][0]["path"])
        real_link = os.link

        def fake_link(src, dst, *args, **kw):
            if Path(dst) == orig_path and Path(src) == Path(d["keep"]["path"]):
                Path(dst).write_bytes(b"another app wrote this")  # 別のアプリが同じ場所に作った
                raise FileExistsError(17, "exists", str(dst))
            return real_link(src, dst, *args, **kw)

        with mock.patch.object(os, "link", side_effect=fake_link):
            m = apply_plan(plan, out=lambda _: None)
        rec = m["moved"][0]
        self.assertEqual(orig_path.read_bytes(), b"another app wrote this")  # 別のファイルは消えていない
        self.assertEqual(Path(rec["to"]).read_bytes(), big)  # 隔離したものも残っている
        self.assertEqual(rec["status"], "needs_check")

    def test_extra_data_blocks_link_and_purge(self):
        a = self.root / "arch"
        big = os.urandom(50_000)
        write(a / "2024/x.bin", big)
        dup = write(a / "2025/x.bin", big)
        try:
            os.setxattr(dup, "user.note", b"only here")
        except OSError:
            self.skipTest("このファイルシステムは xattr に対応していない")
        plan = self.plan(config=Config(folders=[FolderRule(str(a), "archive")]))
        self.assertFalse([p for p in plan["proposals"] if p.get("action") == "link"])
        self.assertTrue(any(x["kind"] == "duplicate-extra-data" for x in plan["info"]))
        # active の重複: 隔離はできるが、自動の完全削除はしない
        os.setxattr(self.root / "photos/IMG_001 (1).jpg", "user.note", b"only here")
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = p["kind"] == "duplicate"
        m = apply_plan(plan, out=lambda _: None)
        mpath = Path(m["manifest_path"])
        ok, ng = purge_candidates(load_manifest(mpath), mpath)
        self.assertTrue(any("本文以外のデータ" in x["why"] for x in ng))
        self.assertFalse(any(x["from"].endswith("IMG_001 (1).jpg") for x in ok))

    def test_purge_rejects_manifest_changed_after_confirmation(self):
        _, mpath = self._quarantined()
        digest = manifest_digest(mpath)
        ok, _ = purge_candidates(load_manifest(mpath), mpath)
        m = load_manifest(mpath)
        m["note"] = "差し替え"
        mpath.write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaises(PlanError):
            purge(mpath, only={purge_key(x) for x in ok}, expected_digest=digest, out=lambda _: None)
        self.assertTrue(all(Path(x["to"]).exists() for x in ok))

    def test_keep_disappears_during_purge_batch(self):
        plan = self.plan()
        for p in plan["proposals"]:
            p["approved"] = p["kind"] == "duplicate"
        m = apply_plan(plan, out=lambda _: None)
        mpath = Path(m["manifest_path"])
        ok, _ = purge_candidates(load_manifest(mpath), mpath)
        dups = [x for x in ok if x["kind"] == "duplicate"]
        self.assertEqual(len(dups), 2)  # 同じ残すファイルを持つ2件
        keep = Path(dups[0]["keep"]["path"])

        def out(msg):
            if msg.startswith("削除") and keep.exists():
                keep.rename(self.root / "moved_away")  # 1件目を消した直後に残すファイルがなくなる

        n = purge(mpath, only={purge_key(x) for x in dups}, out=out)
        self.assertEqual(n, 1)  # 2件目は唯一のコピーになったので消さない
        self.assertEqual(sum(Path(x["to"]).exists() for x in dups), 1)

    def test_undo_conflict_keeps_both(self):
        plan, mpath = self._quarantined()
        rec = load_manifest(mpath)["moved"][0]
        write(Path(rec["from"]), b"new file created later")
        undo(mpath, out=lambda _: None)
        self.assertEqual(Path(rec["from"]).read_bytes(), b"new file created later")
        self.assertTrue(Path(rec["to"]).exists())
        self.assertEqual(next(x for x in load_manifest(mpath)["moved"] if x["to"] == rec["to"])["status"], "needs_check")

    def test_purge_ignores_non_quarantine_records(self):
        _, mpath = self._quarantined()
        m = load_manifest(mpath)
        for x in m["moved"]:
            x["record_type"] = "compress"
        mpath.write_text(json.dumps(m), encoding="utf-8")
        ok, _ = purge_candidates(load_manifest(mpath), mpath)
        self.assertEqual(ok, [])


class ConfigTest(unittest.TestCase):
    def test_roundtrip_and_deepest_match(self):
        with tempfile.TemporaryDirectory() as td:
            c = Config(default_mode="recommended", folders=[
                FolderRule(f"{td}/a", "archive", 1, 'メモ "引用"'), FolderRule(f"{td}/a/b", "active")])
            p = Path(td) / "compacter.toml"
            save_config(c, p)
            c2 = load_config(p)
            self.assertEqual(c2.to_dict(), c.to_dict())
            self.assertEqual(c2.mode_for(Path(td) / "a/x")[0], "archive")
            self.assertEqual(c2.mode_for(Path(td) / "a/b/y")[0], "active")
            self.assertEqual(c2.mode_for(Path(td) / "ab")[0], "recommended")  # 前方一致の誤判定をしない

    def test_invalid_mode_rejected(self):
        with self.assertRaises(ValueError):
            dumps(Config(default_mode="aggressive"))


class ConfirmFlowTest(unittest.TestCase):
    ITEMS = [
        {"path": "a.tmp", "size": 3, "reason": "一時", "risk": "low", "keep": None},
        {"path": "b (1).jpg", "size": 9, "reason": "重複", "risk": "low", "keep": "b.jpg"},
    ]

    def run_flow(self, answers, **kw):
        it = iter(answers)
        return confirm.run([dict(x) for x in self.ITEMS], action="完全削除", reversible=False,
                           ask=lambda _: next(it), out=lambda _: None, **kw)

    def test_no_backup_aborts(self):
        self.assertEqual(self.run_flow(["no"]), [])

    def test_full_flow_with_phrase(self):
        sel = self.run_flow(["yes", "yes", "yes", "2", "delete X/2"],
                            phrase=lambda n: f"delete X/{n}")
        self.assertEqual(len(sel), 2)

    def test_wrong_phrase_aborts(self):
        self.assertEqual(self.run_flow(["yes", "yes", "yes", "2", "delete X/3"],
                                       phrase=lambda n: f"delete X/{n}"), [])

    def test_exclude_changes_count_and_phrase(self):
        # 残るものがない a.tmp は個別確認になる → no で外す → 件数と確認文字列は 1
        sel = self.run_flow(["yes", "yes", "no", "1", "delete X/1"],
                            phrase=lambda n: f"delete X/{n}")
        self.assertEqual([x["path"] for x in sel], ["b (1).jpg"])

    def test_wrong_count_aborts(self):
        self.assertEqual(self.run_flow(["yes", "yes", "yes", "3"]), [])


class VersionTest(unittest.TestCase):
    def test_alpha_is_marked(self):
        import compacter
        from compacter.gui import PAGE as CONFIG_PAGE
        from compacter.review_gui import PAGE as REVIEW_PAGE
        self.assertRegex(compacter.__version__, r"a\d+$")  # PEP 440 の alpha 版
        self.assertEqual(compacter.STAGE, "alpha")
        self.assertIn('class="alpha"', CONFIG_PAGE)
        self.assertIn('class="alpha"', REVIEW_PAGE)


if __name__ == "__main__":
    unittest.main()


class WebConfirmationTest(unittest.TestCase):
    ITEMS = [
        {"k": "a", "risk": "low", "keep": None, "obvious": True},
        {"k": "b", "risk": "medium", "keep": "x"},
    ]

    def ok_req(self, **kw):
        req = {"selected": ["a", "b"], "backup": True, "list_checked": True,
               "flagged_confirmed": ["b"], "count": "2", "phrase": "delete R/2"}
        req.update(kw)
        return req

    def check(self, phrase=None, **kw):
        return confirm.validate_web_confirmation(self.ITEMS, "k", self.ok_req(**kw), phrase)

    def test_ok(self):
        self.assertEqual(len(self.check(phrase="delete R/2")), 2)

    def test_each_step_enforced(self):
        for kw in ({"backup": False}, {"list_checked": False}, {"flagged_confirmed": []},
                   {"count": "3"}, {"selected": ["a", "zzz"]}, {"selected": []}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(**kw)
        with self.assertRaises(ValueError):
            confirm.validate_web_confirmation(self.ITEMS, "k", self.ok_req(phrase="delete R/3"), "delete R/2")
