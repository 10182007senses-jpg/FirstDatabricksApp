"""図が、今の表の定義と食い違っていないかを確かめる。"""
import importlib.util
from pathlib import Path

from scheduler.schema import TABLES

ARCH = Path(__file__).resolve().parents[1] / "docs" / "architecture"
spec = importlib.util.spec_from_file_location("make_diagrams", ARCH / "make_diagrams.py")
diagrams = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagrams)


def test_er_diagrams_have_every_table_once():
    drawn = [t for _, columns, _ in diagrams.ER.values() for col in columns for t in col if not t.startswith("*")]
    assert sorted(drawn) == sorted(TABLES)
    assert set(diagrams.JP) == set(TABLES)


def test_saved_diagrams_are_up_to_date(tmp_path):
    """表や図を変えたら python docs/architecture/make_diagrams.py で作り直す。"""
    for name in diagrams.make_all(tmp_path):
        assert (tmp_path / name).read_text("utf-8") == (ARCH / name).read_text("utf-8"), name
