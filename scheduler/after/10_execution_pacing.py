import os

def schedule(context):
    state = context["state"]
    state["autonomous_steps"] = 0 if context["event"] else state.get("autonomous_steps", 0) + 1
    if state["autonomous_steps"] >= int(os.getenv("MAX_FAST_STEPS", "20")):
        state["autonomous_steps"] = 0
        context["wait"] = int(os.getenv("SLOW_STEP_DELAY", "1"))
    return context
