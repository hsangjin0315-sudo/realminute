from ... import desktop_authoring


def write(task, send) -> str:
    return desktop_authoring.write_gemini(task.key, task.system, task.material, send)
