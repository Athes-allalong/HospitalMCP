"""Gender guardrail: the chatbot never assumes genders (raised in the team review)."""
from hospital_mcp.agent import chat, system_prompt
from hospital_mcp.guardrails import GENDER_RULE, check_reply, enforce_gender_neutral, neutralize
from hospital_mcp.identity import public_identity
from hospital_mcp.services.context import Ctx


def test_detects_assumed_gender():
    assert check_reply("Dr. Ananya Sharma is free. She has 14 years of experience.") == ["she"]
    assert set(check_reply("Mr. Rao, he will see you; ask him, sir.")) == {"mr", "he", "him", "sir"}
    assert check_reply("Dr. Sharma is free at 3 PM. They have 14 years of experience.") == []


def test_no_false_alarms_on_ordinary_words():
    for text in ("Dr. Vikram Malhotra (MS Orthopaedics) is available.", "Don't miss your 10:00 slot.",
                 "The chemist is open; check the heliport and Hershey ward.", "Shelf B, theme park, history."):
        assert check_reply(text) == [], text


def test_neutralize_keeps_meaning():
    out = neutralize("He is a cardiologist; his room is A2-11. You can see her at 3 PM, sir.")
    assert check_reply(out) == []
    assert out == "They are a cardiologist; their room is A2-11. You can see them at 3 PM."


def test_words_the_user_used_are_allowed():
    reply, action = enforce_gender_neutral("Your mother can see Dr. Rao; she should bring her reports.",
                                           ["My mother needs a cardiologist, she is 70"])
    assert action == "clean" and "she" in reply


def test_model_rewrite_is_preferred_then_fallback():
    good = lambda msgs, tools: {"content": "Dr. Rao is free at 3 PM. They have 12 years of experience."}
    reply, action = enforce_gender_neutral("Dr. Rao is free at 3 PM. He has 12 years of experience.", ["free?"], good)
    assert action == "rewritten" and "They" in reply
    stubborn = lambda msgs, tools: {"content": "He is still free."}
    reply, action = enforce_gender_neutral("He is free.", ["free?"], stubborn)
    assert action == "neutralized" and reply == "They are free."


def test_chatbot_reply_is_guarded_end_to_end(db):
    pub = Ctx(db, public_identity("H001"))
    replies = iter([{"content": "Dr. Ananya Sharma is a cardiologist. She sees patients on Mondays."},
                    {"content": "Dr. Ananya Sharma is a cardiologist and sees patients on Mondays."}])
    out = chat(pub, [], "Tell me about Dr. Ananya Sharma", hospital_name="Dummy Hospital",
               llm=lambda m, t: next(replies))
    assert out["guardrail"] == "rewritten" and check_reply(out["reply"]) == []
    assert GENDER_RULE in system_prompt(pub, "Dummy Hospital")
