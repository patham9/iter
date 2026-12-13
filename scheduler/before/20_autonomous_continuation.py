def schedule(context):
    if context["state"].get("post_task_mode", False):
        context["instructions"].append("[NO NEW USER INPUT. CONTINUE AUTONOMOUS WORK. DO NOT REPEAT THE PREVIOUS RESPONSE. ONLY USE send FOR GENUINELY NEW INFORMATION OR WHEN USER INPUT IS NEEDED.]")
        context["stop"] = True
    return context
