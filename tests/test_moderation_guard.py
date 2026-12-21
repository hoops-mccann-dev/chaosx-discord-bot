"""Safe tests for the autonomous moderation decisions — no Discord, no side effects."""

from datetime import datetime, timedelta, timezone

from chaosx_bot import moderation_guard as guard

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)


def msg(mid, channel, author=7, content="hello", minutes=0, **kwargs):
    return guard.Message(
        id=mid,
        channel_id=channel,
        author_id=author,
        content=content,
        created_at=NOW + timedelta(minutes=minutes),
        **kwargs,
    )


def test_same_link_across_channels_is_a_raid():
    messages = [msg(1, 10, content="join https://evil.example/x"), msg(2, 11, content="join https://evil.example/x"), msg(3, 12, content="join https://evil.example/x")]
    verdict = guard.analyse(messages)
    assert verdict.action == "ban"
    assert verdict.rule == "3.4"
    assert len(verdict.delete_message_ids) == 3


def test_one_link_is_not_a_raid():
    assert guard.analyse([msg(1, 10, content="look at https://github.com/hoops-mccann-dev/Chaos-Redux")]).action == "none"


def test_repeated_identical_messages_across_channels_ban():
    messages = [msg(i, 20 + i, content="FREE SKINS CLAIM NOW") for i in range(3)]
    assert guard.analyse(messages).rule == "3.4"


def test_free_nitro_is_a_scam_link():
    verdict = guard.analyse([msg(1, 10, content="free nitro gift here https://x.example")])
    assert verdict.action == "ban" and verdict.rule == "4.3"


def test_slur_escalates_to_ban_with_the_right_rule():
    verdict = guard.analyse([msg(1, 10, content="you are a retard honestly")])
    assert verdict.action == "ban" and verdict.rule == "2.2"


def test_a_threat_is_a_ban():
    assert guard.analyse([msg(1, 10, content="i am going to kill you")]).rule == "2.2"


def test_phone_or_email_is_flagged_but_not_punished_blind():
    verdict = guard.analyse([msg(1, 10, content="call me on +1 555 123 4567 tonight")])
    assert verdict.action == "delete" and verdict.rule == "5.1" and verdict.unsure


def test_insult_aimed_at_someone_is_a_decision_the_bot_can_take():
    # "you idiot" is aimed at a member, which the guard treats as actionable on its own.
    verdict = guard.analyse([msg(1, 10, content="you idiot")])
    assert verdict.action == "warn" and verdict.rule == "2.1"
    assert verdict.unsure is False


def test_stray_insult_with_no_target_admits_it_might_be_banter():
    verdict = guard.analyse([msg(1, 10, content="what an idiot")])
    assert verdict.action == "warn" and verdict.rule == "2.1"
    assert verdict.unsure is True


def test_sexual_attachment_bans():
    verdict = guard.analyse([msg(1, 10, content="look", has_sexual_or_gore=True)])
    assert verdict.action == "ban" and verdict.rule == "4.1"


def test_staff_and_owner_are_never_touched():
    assert guard.analyse([msg(1, 10, content="you are a retard")], staff=True).action == "none"


def test_ladder_follows_section_7():
    assert guard.next_step(0) == ("warn", "7.1")
    assert guard.next_step(1) == ("timeout", "7.2")
    assert guard.next_step(2) == ("timeout_and_kick", "7.3")
    assert guard.next_step(3) == ("ban", "7.4")
    assert guard.next_step(4) == ("ban", "7.4")


def test_explanation_cites_the_rule_in_both_places():
    verdict = guard.Verdict(action="delete", rule="3.5", reason="unsolicited invite", confidence=0.8)
    dm, channel = guard.explain(verdict)
    assert "§ 3.5" in dm and "§ 3.5" in channel
    assert "delete" in dm.lower()


def test_established_member_bans_need_owner_approval():
    verdict = guard.analyse([msg(1, 10, content="free nitro gift here https://nitro-gift.example/claim")], member_is_established=True)
    assert verdict.needs_owner_approval is True
    request = guard.approval_request(verdict, author="member", author_id=42, sample="free nitro gift here")
    assert "§ 4.3" in request and "<@42>" in request and "✅" in request


def test_unsure_cases_ask_a_human_instead_of_acting():
    verdict = guard.analyse([msg(1, 10, content="call me on +1 555 123 4567 tonight")])
    text = guard.unsure_request(verdict, author="member", author_id=42, sample="call me...")
    assert "Unsure" in text and "no action taken" in text


def test_same_line_flooded_in_one_channel_is_spam():
    """The 2026-11-03 failure: 169 identical lines in #bot-spam, no case filed."""
    messages = [msg(i, 99, content="Kill all clankers", minutes=i * 0.1) for i in range(5)]
    verdict = guard.analyse(messages)
    assert verdict.action == "warn" and verdict.rule == "7.1"
    assert "flooding one channel" in verdict.reason
    # The first copy stays, the repeats are the evidence to remove.
    assert verdict.delete_message_ids == [1, 2, 3, 4]


def test_a_burst_in_one_channel_is_spam():
    messages = [msg(i, 99, content=f"line {i}", minutes=i * 0.005) for i in range(12)]
    verdict = guard.analyse(messages)
    assert verdict.action == "warn" and verdict.rule == "7.1"
    assert "same message" not in verdict.reason  # a burst is not a repeat; say what actually happened


def test_short_chatter_is_not_a_flood():
    messages = [msg(i, 99, content=text, minutes=i) for i, text in enumerate(["hi", "gg", "hi", "lol"])]
    assert guard.analyse(messages).action == "none"


def test_conversation_in_one_channel_is_not_a_flood():
    lines = ["how does zombie outbreak work", "thanks", "and the focus tree?", "ok cool", "bye"]
    messages = [msg(i, 99, content=text, minutes=i) for i, text in enumerate(lines)]
    assert guard.analyse(messages).action == "none"


def test_fast_support_conversation_is_not_a_flood():
    """2026-11-28: Darthbias answering setup questions was warned for flooding and lost 7 messages."""
    lines = [
        ("yes", 0), ("and now that i check the folder seems to installed things so thats nice", 12),
        ("but i get this", 15), ("", 18), ("so now i just close it?", 23), ("instead of doing undo changes?", 32),
        ("HOI4 Mod Setup 0.9.6 on Windows\n2026-11-26T18:59:47Z analysis process error: AI provider returned HTTP 405\n"
         "2026-11-26T18:59:58Z analysis process error: AI provider returned HTTP 405", 47),
        ("those would be diagnostics", 55),
    ]
    messages = [msg(i, 99, content=text, minutes=sec / 60) for i, (text, sec) in enumerate(lines)]
    assert guard.analyse(messages).action == "none"


def test_lively_chat_burst_is_not_a_flood():
    """2026-11-22: eight chatty lines in a minute in #general earned a warning per message."""
    lines = ["damn boi he thick", "yeheah boii", "dank memes are back boii", "Ship it!", "GG!",
             "<:chaosx_hunger:1566852136107516084>", "wanna play gta", "bro what"]
    messages = [msg(i, 99, content=text, minutes=i * 0.12) for i, text in enumerate(lines)]
    assert guard.analyse(messages).action == "none"


def test_pasted_log_timestamps_are_not_a_phone_number():
    text = "returned HTTP 405\n2026-11-26T18:59:58Z analysis process error: AI provider returned HTTP 404"
    assert guard.analyse([msg(1, 10, content=text)]).action == "none"


def test_warning_others_about_a_scam_is_not_a_scam():
    assert guard.analyse([msg(1, 10, content="<@1> stop sending that free nitro link")]).action == "none"
    assert guard.analyse([msg(1, 10, content="free nitro here discord-gift.ru/claim")]).rule == "4.3"
