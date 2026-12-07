from .governor import GOV


@GOV.tool("restart_service")
def restart_service(name):
    return name
