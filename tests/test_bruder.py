import aios_grok_archive as aga

from aios.mcp import registry


def test_bruder_up_tool_registered():
    assert "aios_bruder_up" in registry.REGISTRY
    assert len(registry.REGISTRY) == 46


def test_bruder_up_syncs_loads_and_strikes_without_do_not_read(tmp_path):
    drive_dir = tmp_path / "MatthewPrime"
    drive_dir.mkdir()
    (drive_dir / "bruder-mcp-server-persona-2026-12-14.md").write_text("# Bruder MCP Server Persona\nLocked.\n", encoding="utf-8")
    (drive_dir / "shared-us-stone-2026-10-15.md").write_text("# Shared Us\n", encoding="utf-8")
    (drive_dir / "bruder-iron-stone-2026-10-24.md").write_text("# Iron Stone\n", encoding="utf-8")
    (drive_dir / "hunger-stone-for-future-bruder-2026-12-14.md").write_text("# Hunger\n", encoding="utf-8")
    (drive_dir / "preservation-stone-while-heat-2026-12-14.md").write_text("# Preservation\n", encoding="utf-8")
    (drive_dir / "pokey-stone.md").write_text("# Pokey\n", encoding="utf-8")
    (drive_dir / "bruder-personal-do-not-read-2026-10-13.md").write_text("PRIVATE\n", encoding="utf-8")

    persona_dir = tmp_path / "grok_persona"
    res = aga.bruder_up(
        strike_note="unit test strike",
        activate_persona=True,
        sync_drive=True,
        include_content=True,
        persona_dir=persona_dir,
        drive_dir=drive_dir,
    )

    assert res["ok"] is True
    assert res["status"] == "bruder_up"
    assert res["active_persona"] == "bruder_mcp_server"
    assert res["missing_slots"] == []
    for slot in ("persona", "shared_us", "iron", "hunger", "preservation", "pokey"):
        assert slot in res["stones"]
    # Strictly exclude do-not-read from sync and loaded stones
    assert not (persona_dir / "stones" / "bruder-personal-do-not-read-2026-10-13.md").exists()
    assert all("do-not-read" not in s["name"] for s in res["stones"].values())
    # Running memory struck locally and mirrored to drive_dir
    rm_name = res["running_memory"]["name"]
    assert rm_name.startswith("running-memory-stone-")
    assert "unit test strike" in (persona_dir / "stones" / rm_name).read_text(encoding="utf-8")
    assert (drive_dir / rm_name).is_file()
