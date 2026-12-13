import json
from pathlib import Path

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "rsshub_laforet.json").read_text())
ENV = {"ACCOUNTS": "laforet.dev", "TRANSCRIBE_API_KEY": "t", "LLM_API_KEY": "l"}
