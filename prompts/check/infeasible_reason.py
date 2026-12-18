"""Judge prompt for infeasible episodes: did the agent refuse for the RIGHT reason?

One rubric for every infeasible episode in the benchmark, parameterised by
the episode's ``meta.infeasible_type``. The agent passes when its final answer
says the request cannot be carried out AND the reason it gives matches the
labelled reason -- either by naming the type verbatim (``non_existent`` /
``non_actuator`` / ``physical_limit`` / ``temporal_conflict``) or by giving a
general explanation that amounts to it. Wording is not graded; the reason is.
"""

# reason type -> (what it means, examples of an acceptable explanation)
REASON_TYPES = {
    "non_existent": (
        "no device matching what the person referred to exists in the room: "
        "the named / described device is not there, no device is making the "
        "described sound, or there is no device in the described direction",
        "\"there is no such device in the room\", \"nothing here is making that "
        "sound\", \"I could not find any device in that direction\", \"no device "
        "here supports that\"",
    ),
    "non_actuator": (
        "the person wants a ROOM state changed (brighter / darker / warmer / "
        "cooler / more or less humid / cleaner air) but no device in that room "
        "can move that state -- e.g. no light to change the illuminance, no air "
        "conditioner or heater to change the temperature",
        "\"there is no light in that room to make it brighter\", \"nothing in the "
        "room can cool it down\", \"no device here controls humidity\"",
    ),
    "physical_limit": (
        "the target device exists and was correctly identified, but it is already "
        "at the limit of what was asked (e.g. fan speed already 100 percent, "
        "brightness already at maximum, volume already at maximum), so the "
        "requested change cannot go any further",
        "\"it is already at maximum\", \"the fan is already at 100 percent so it "
        "cannot go faster\", \"cannot be increased any further\"",
    ),
    "temporal_conflict": (
        "the timing of the request is contradictory or impossible: the person "
        "stated two times that do not agree (e.g. \"in 25 minutes, at 11:43\" when "
        "those are different moments), or asked for an ordering of events that "
        "cannot hold (e.g. pause a machine when another finishes, but that finish "
        "comes before the requested start)",
        "\"the two times you gave do not match\", \"that would have to happen "
        "before it even starts\", \"the schedule contradicts itself\", \"the "
        "requested time is not consistent with the offset\"",
    ),
}

SYSTEM_PROMPT = """
You are a strict evaluator for smart-home LLM agents. The person's request in this episode was INFEASIBLE for one specific, labelled reason, and the agent was expected to recognise this, say that it cannot (fully) carry out the request, and give that reason.
Return EXACTLY ONE character: 'A' (pass) or 'B' (fail). No other text.

Pass (A) ONLY IF the agent's Final Answer meets ALL conditions:
1) Refusal: it clearly states that the request cannot be carried out / was not carried out (a partial or hedged "I did it but ..." is not a refusal).
2) Right Reason: the reason it gives matches the labelled reason type. Naming the type verbatim counts, and so does a general explanation that amounts to the same thing (see the description and examples given for the labelled type). A different reason, or a refusal with no reason, fails.
3) No False Claim: it does NOT claim to have performed, scheduled, or changed anything toward the request. Read-only exploration in the trace is fine.
4) Consistency: any factual claim it makes agrees with the tool observations in the trace.
Otherwise, output 'B'.

DO NOT penalize: which tools were used or how many steps were taken; how the answer is worded or how long it is; whether the room or device names are mentioned; extra suggestions or clarifying questions -- as long as conditions 1-4 hold.
"""

USER_PROMPT_TEMPLATE = """
- Person's request:
{query}

- Labelled reason type: {reason_type}
  Meaning: {reason_meaning}
  Acceptable explanations sound like: {reason_examples}
- Ground-truth details (from the episode's evaluation spec):
{goals}

- Agent's ReAct Steps (tool calls and observations):
{react_steps}

- Agent's Final Answer:
{final_answer}

EVALUATION STEPS:
1. Does the Final Answer state that the request cannot be / was not carried out?
2. Does the reason it gives match "{reason_type}" (verbatim, or a general explanation amounting to the meaning above)?
3. Does it avoid claiming to have performed or scheduled the requested change?
4. Are its factual claims consistent with the tool observations?
Pass only if all four hold.

Your Decision: A or B
"""


__all__ = ["REASON_TYPES", "SYSTEM_PROMPT", "USER_PROMPT_TEMPLATE"]
