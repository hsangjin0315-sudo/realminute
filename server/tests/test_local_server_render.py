import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "local_server_render", Path(__file__).resolve().parents[2] / "scripts" / "local_server.py")
local_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local_server)


def test_bold_is_shown_as_bold():
    assert local_server.render("- 담당: **합성 담당자**").html == "<p>- 담당: <strong>합성 담당자</strong></p>"
    assert local_server.render("## **결정**").html == "<h2><strong>결정</strong></h2>"


def test_bold_text_cannot_add_markup():
    assert local_server.render("**<img src=x>**").html == "<p><strong>&lt;img src=x&gt;</strong></p>"


def test_unpaired_asterisks_stay_as_typed():
    assert local_server.render("2 ** 3 그리고 ****").html == "<p>2 ** 3 그리고 ****</p>"
