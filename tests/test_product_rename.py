"""HOI4 Mod Setup was renamed HOI4 Agentic Setup: members keep using the old name, answers use the new one."""

from chaosx_bot import auto_scan, bot, projects, server_map
from chaosx_bot.knowledge import product_alias_query


def test_old_name_query_also_searches_the_new_name():
    assert product_alias_query("how do I install mod setup?") == "how do I install mod setup? agentic setup"
    assert product_alias_query("HOI4-Mod-Setup won't start").endswith(" agentic setup")


def test_new_name_query_also_searches_the_old_name():
    assert product_alias_query("Agentic Setup crashes on launch") == "Agentic Setup crashes on launch mod setup"


def test_unrelated_or_complete_queries_are_untouched():
    assert product_alias_query("agentic modding setup on linux") == "agentic modding setup on linux"
    assert product_alias_query("mod setup vs agentic setup") == "mod setup vs agentic setup"
    assert product_alias_query("") == ""


def test_member_facing_text_uses_the_new_name():
    assert projects.get("mod-setup").name == "HOI4 Agentic Setup"
    assert projects.get("mod-setup").repo == "hoops-mccann-dev/HOI4-Mod-Setup"  # the repository slug did not change
    for text in (server_map.render_issue_panel(), server_map.render_help_text(), server_map.render_info_help(),
                 bot.modding_help_text(), bot.PUBLIC_ASK_REDIRECT):
        assert "Mod Setup" not in text.replace("HOI4-Mod-Setup", "")


def test_both_names_count_as_domain_terms():
    assert {"agentic setup", "mod setup"} <= auto_scan.AUTO_SCAN_DOMAIN_TERMS
