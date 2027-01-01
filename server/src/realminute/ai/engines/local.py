from ... import local_llm


def write(task, send) -> str:
    return local_llm.LocalModel(task.url, task.model).complete(task.system, task.material, send)
