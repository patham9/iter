def schedule(context):
    if context["event"]:
        context["state"].update(autonomous_steps=0, new_burst=False, post_task_mode=False)
        context["stop"] = True
    return context
