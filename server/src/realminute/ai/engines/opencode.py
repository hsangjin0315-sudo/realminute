from ... import desktop_cli


def write(task, send) -> str:
    opts = {k: getattr(task, k) for k in ("company", "source", "model")}
    return desktop_cli.write("opencode", desktop_cli.tool_environment(task.env), task.system, task.material, send,
                             **opts)
