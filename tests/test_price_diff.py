"""Проверки сравнения каталога и прайса. Запуск: python -m unittest discover -s tests -v"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import price_diff  # noqa: E402

SUPPLIER_HEADER = "артикул;название;цена_упаковки;штук_в_упаковке;остаток_упаковок"
CATALOG_HEADER = "артикул;цена_за_штуку;остаток_в_штуках"


def run(catalog: list[str], supplier: list[str]) -> dict:
    return price_diff.build_report([CATALOG_HEADER, *catalog], [SUPPLIER_HEADER, *supplier])


def skus(report: dict, group: str) -> list[str]:
    return [e["sku"] for e in report["groups"][group]]


def entry(report: dict, group: str, sku: str) -> dict:
    return next(e for e in report["groups"][group] if e["sku"] == sku)


class NormalizationTest(unittest.TestCase):
    def test_space_and_case(self):
        self.assertEqual(price_diff.normalize_sku(" pbm-101 "), "PBM-101")

    def test_lowercase_sku_matches_catalog(self):
        r = run(["PBM-101;240;6"], ["pbm-101 ;Свеча;240;1;6"])
        self.assertEqual(skus(r, "unchanged"), ["PBM-101"])
        self.assertEqual(skus(r, "new"), [])
        # исходная строка видна как есть, с пробелом и нижним регистром
        self.assertEqual(entry(r, "unchanged", "PBM-101")["sources"]["supplier"][0]["raw"],
                         "pbm-101 ;Свеча;240;1;6")

    def test_no_header_is_ok(self):
        r = price_diff.build_report(["PBM-1;10;1"], ["PBM-1;А;10;1;1"])
        self.assertEqual(skus(r, "unchanged"), ["PBM-1"])


class DuplicatesTest(unittest.TestCase):
    def test_identical_duplicate_counted_once(self):
        r = run(["PBM-101;240;6"], ["pbm-101 ;Свеча;260;1;9", "PBM-101;Свеча;260;1;9"])
        self.assertEqual(skus(r, "review"), [])
        stock = entry(r, "stock_changes", "PBM-101")
        self.assertEqual(stock["new_stock"], 9)  # не 18
        self.assertEqual(stock["identical_duplicates_merged"], 1)
        self.assertEqual(len(stock["sources"]["supplier"]), 2)

    def test_price_conflict_goes_to_review(self):
        r = run(["PBM-310;1050;4"], ["PBM-310;Цепь;1100;1;5", "PBM-310;Цепь;1180;1;5"])
        self.assertEqual(skus(r, "review"), ["PBM-310"])
        for group in ("new", "price_changes", "stock_changes", "unchanged"):
            self.assertEqual(skus(r, group), [], group)
        e = entry(r, "review", "PBM-310")
        self.assertEqual(e["reasons"][0]["code"], "conflict_duplicate")
        self.assertIn("цена_упаковки", e["reasons"][0]["message"])
        self.assertEqual([s["line"] for s in e["sources"]["supplier"]], [2, 3])

    def test_name_conflict_goes_to_review(self):
        r = run([], ["PBM-1;Цепь;100;1;5", "PBM-1;Трос;100;1;5"])
        self.assertIn("название", entry(r, "review", "PBM-1")["reasons"][0]["message"])


class InvalidValuesTest(unittest.TestCase):
    def test_empty_price_not_replaced_by_catalog(self):
        r = run(["PBM-520;1450;2"], ["PBM-520;Звезда;;1;3"])
        self.assertEqual(skus(r, "review"), ["PBM-520"])
        self.assertEqual(entry(r, "review", "PBM-520")["reasons"][0]["code"], "empty_price")
        self.assertEqual(skus(r, "unchanged") + skus(r, "price_changes") + skus(r, "stock_changes"), [])

    def test_zero_pack_size_no_division(self):
        r = run([], ["PBM-820;Рычаг;300;0;3"])
        self.assertEqual(skus(r, "review"), ["PBM-820"])
        self.assertEqual(skus(r, "new"), [])
        self.assertEqual(entry(r, "review", "PBM-820")["reasons"][0]["code"], "zero_pack")

    def test_empty_and_garbage_pack_size(self):
        r = run([], ["A-1;X;100;;1", "A-2;X;100;abc;1", "A-3;X;100;1.5;1"])
        self.assertEqual(skus(r, "review"), ["A-1", "A-2", "A-3"])
        for e in r["groups"]["review"]:
            self.assertEqual(e["reasons"][0]["code"], "bad_pack")

    def test_non_numeric_values(self):
        r = run([], ["A-1;X;сто;1;1", "A-2;X;100;1;много"])
        self.assertEqual(skus(r, "review"), ["A-1", "A-2"])

    def test_wrong_column_count(self):
        r = run([], ["A-1;X;100;1"])
        self.assertEqual(entry(r, "review", "A-1")["reasons"][0]["code"], "bad_columns")


class GroupsTest(unittest.TestCase):
    def test_zero_stock_is_change_and_unavailable(self):
        r = run(["PBM-410;900;3"], ["PBM-410;Колодки;900;1;0"])
        self.assertEqual(skus(r, "review"), [])
        self.assertEqual(skus(r, "price_changes"), [])
        e = entry(r, "stock_changes", "PBM-410")
        self.assertEqual((e["old_stock"], e["new_stock"], e["delta"]), (3, 0, "-3"))
        self.assertTrue(e["unavailable_for_publication"])
        self.assertEqual(r["unavailable_for_publication"], ["PBM-410"])
        self.assertIn("НЕДОСТУПЕН ДЛЯ ПУБЛИКАЦИИ", price_diff.render_text(r))

    def test_new_position(self):
        r = run([], ["PBM-810;Грипсы;1790;1;4"])
        e = entry(r, "new", "PBM-810")
        self.assertEqual((e["price"], e["stock"]), ("1790", 4))
        self.assertFalse(e["unavailable_for_publication"])

    def test_unchanged(self):
        r = run(["PBM-700;600;8"], ["PBM-700;Фильтр;600;1;8"])
        self.assertEqual(skus(r, "unchanged"), ["PBM-700"])
        self.assertEqual(skus(r, "price_changes") + skus(r, "stock_changes"), [])

    def test_pack_conversion(self):
        r = run(["PBM-205;220;2"], ["PBM-205;Трос;2400;10;2"])
        p, s = entry(r, "price_changes", "PBM-205"), entry(r, "stock_changes", "PBM-205")
        self.assertEqual((p["old_price"], p["new_price"], p["delta"]), ("220", "240", "+20"))
        self.assertEqual((s["old_stock"], s["new_stock"], s["delta"]), (2, 20, "+18"))

    def test_fractional_unit_price(self):
        r = run([], ["A-1;X;100;3;1"])
        self.assertEqual(entry(r, "new", "A-1")["price"], "33.33")

    def test_missing_in_supplier_is_reported(self):
        r = run(["OLD-1;100;1"], [])
        self.assertEqual(skus(r, "missing_in_supplier"), ["OLD-1"])


class SampleDataTest(unittest.TestCase):
    """Все спорные случаи из задания на файлах-примерах, через настоящий CLI."""

    def test_cli_on_sample_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt, js = Path(tmp) / "r.txt", Path(tmp) / "r.json"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "price_diff.py"),
                 "--report-txt", str(txt), "--report-json", str(js)],
                capture_output=True, text=True, encoding="utf-8", cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            r = json.loads(js.read_text(encoding="utf-8"))
            self.assertEqual(txt.read_text(encoding="utf-8"), proc.stdout.split("\nОтчёт сохранён")[0])

        self.assertEqual(skus(r, "new"), ["PBM-810"])
        self.assertEqual(skus(r, "price_changes"), ["PBM-101", "PBM-205"])
        self.assertEqual(skus(r, "stock_changes"), ["PBM-101", "PBM-205", "PBM-410"])
        self.assertEqual(skus(r, "unchanged"), ["PBM-700"])
        self.assertEqual(skus(r, "review"), ["PBM-310", "PBM-520", "PBM-820"])
        self.assertEqual(r["unavailable_for_publication"], ["PBM-410"])
        codes = {e["sku"]: e["reasons"][0]["code"] for e in r["groups"]["review"]}
        self.assertEqual(codes, {"PBM-310": "conflict_duplicate", "PBM-520": "empty_price",
                                 "PBM-820": "zero_pack"})

    def test_missing_file_exit_code(self):
        self.assertEqual(price_diff.main(["--catalog", "нет_такого.csv"]), 2)


if __name__ == "__main__":
    unittest.main()
