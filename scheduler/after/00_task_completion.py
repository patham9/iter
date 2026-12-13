import os

def schedule(context):
    if "nop" in context["tool_calls"]:
        context["state"].update(new_burst=True, autonomous_steps=0)
        context["wait"] = int(os.getenv("SLOW_STEP_DELAY", "1"))
        context["stop"] = True
    return context
