"""Unit tests for the Twenty migration script's pure helpers.

The script itself only talks to real databases on the server; these
tests cover the mapping functions that decide what lands where.
"""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_from_twenty.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("migrate_from_twenty", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_map_folder_gmail_labels_are_not_folders(mod):
    assert mod._map_folder("SENT", True) == "Sent"
    assert mod._map_folder("UNREAD", True) == "INBOX"
    assert mod._map_folder("CATEGORY_PERSONAL", True) == "INBOX"
    assert mod._map_folder("IMPORTANT", True) == "INBOX"
    assert mod._map_folder("TRASH", True) == "Trash"
    assert mod._map_folder("SPAM", True) == "Spam"


def test_map_folder_imap_names_kept(mod):
    assert mod._map_folder("Sent Messages", False) == "Sent"
    assert mod._map_folder("INBOX", False) == "INBOX"
    assert mod._map_folder("csomall店铺邮件", False) == "csomall店铺邮件"


def test_pick_folder_prefers_inbox(mod):
    assert mod._pick_folder(["UNREAD", "INBOX"], True) == "INBOX"
    assert mod._pick_folder(["SENT"], True) == "Sent"
    assert mod._pick_folder([], True) == "INBOX"


def test_stage_map_covers_twenty_stages(mod):
    assert mod.STAGE_MAP == {
        "NEW": "询盘",
        "SCREENING": "已确认",
        "PROPOSAL": "报价已发",
        "MEETING": "谈判",
        "CUSTOMER": "成交",
    }


def test_registry_maps(mod):
    assert mod.LINK_STATUS_MAP["DAI_SHEN_HE"] == "待审核"
    assert mod.LINK_STATUS_MAP["YI_SHANG_XIAN"] == "已上线"
    assert mod.LINK_VALUE_MAP["GAO"] == "高"
    assert mod.LINK_TYPE_MAP["MU_LU"] == "目录"


def test_micros_to_amount(mod):
    assert mod._micros_to_amount(1_500_000) == 1.5
    assert mod._micros_to_amount(None) is None


def test_mapping_round_trip(mod, tmp_path):
    path = tmp_path / "mapping.json"
    mapping = mod.Mapping(path)
    mapping.put("companies", "uuid-1", 42)
    mapping.save()
    assert json.loads(path.read_text())["companies"]["uuid-1"] == 42
    reloaded = mod.Mapping(path)
    assert reloaded.get("companies", "uuid-1") == 42
    assert reloaded.get("companies", "uuid-2") is None
