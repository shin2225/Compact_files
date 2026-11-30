"""一時ディレクトリに作ったダミーファイルだけを使うテスト。"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from compacter import confirm
from compacter.actions import apply_plan, load_manifest, purge, purge_candidates, undo
from compacter.confirm import items_from_plan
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
        write(self.root / "backup/deep/IMG_001.jpg", big)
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
                                   self.root / "backup/deep/IMG_001.jpg"})
        self.assertEqual(d["bytes_saved"], 600_000)

    def test_prefer(self):
        d = [p for p in self.plan(prefer=[self.root / "backup"])["proposals"]
             if p["kind"] == "duplicate"][0]
        self.assertEqual(Path(d["keep"]["path"]), self.root / "backup/deep/IMG_001.jpg")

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
