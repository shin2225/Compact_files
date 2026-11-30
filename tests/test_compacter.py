# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""一時ディレクトリに作ったダミーファイルだけを使うテスト。"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from compacter import confirm
from compacter.actions import apply_plan, load_manifest, purge, purge_candidates, undo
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
        ok, ng = purge_candidates(load_manifest(mpath))
        dup_ng = [x for x in ng if x["kind"] == "duplicate"]
        self.assertEqual(len(dup_ng), 2)  # 唯一のコピーかもしれないので消さない
        self.assertFalse(any(x["kind"] == "duplicate" for x in ok))

    def test_purge_deletes_only_selected(self):
        _, mpath = self._quarantined()
        ok, _ = purge_candidates(load_manifest(mpath))
        target = ok[0]["to"]
        self.assertEqual(purge(mpath, only={target}, out=lambda _: None), 1)
        self.assertFalse(Path(target).exists())
        ok2, _ = purge_candidates(load_manifest(mpath))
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
