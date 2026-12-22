import json, os
DATA = json.load(open(os.path.join(os.environ["FORGE_SURGEON_HOME"], "config.json")))
PORT = int(os.environ.get("FORGE_SURGEON_PORT") or DATA["server"]["port"])
