def schedule(context):
    state = context["state"]
    if state.get("new_burst", True):
        state.update(post_task_mode=True, new_burst=False)
        context["instructions"].append("[TASK COMPLETED. DO NOT RE-SEND THE COMPLETED RESPONSE BUT SEND IN CASE YOU FORGOT. NOW QUERY FOR AND PICK A TASK BASED ON YOUR GOALS, PREFERABLY MEMORY CONSOLIDATION: FINDING EPISODES WHICH SUPPORT / CONTRADICT LTM ITEMS, LINKING EPISODES, PROMOTING USEFUL MEMORIES]")
        context["status"] = "Autonomous task selection"
        context["stop"] = True
    return context
