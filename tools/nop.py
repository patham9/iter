DESCRIPTION = "Perform no action if task is complete and send was already used to report back results, do not re-send!"

def run(**ignored):  # arguments the model may attach are accepted and ignored
    print("NOP")
    return "SUCCESS"
