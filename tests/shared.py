import json
from pathlib import Path

import httpx

from instagram_rss import config, main, store

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "rsshub_laforet.json").read_text())
ENV = {"ACCOUNTS": "laforet.dev", "TRANSCRIBE_API_KEY": "t", "LLM_API_KEY": "l"}

FIXTURES = Path(__file__).parent / "fixtures"
DEEPSEEK_CHAT = json.loads((FIXTURES / "deepseek_chat.json").read_text())
GROQ_TRANSCRIPTION = json.loads((FIXTURES / "groq_transcription.json").read_text())
BALANCE = json.loads((FIXTURES / "deepseek_balance.json").read_text())
# ffprobe duration of the mp3 sent to Groq when groq_transcription.json was recorded.
GROQ_SECONDS = 11.745

PIPELINE_ENV = {
    "ACCOUNTS": "laforet.dev",
    "TRANSCRIBE_API_KEY": "stt-key",
    "LLM_API_KEY": "llm-key",
    "RSSHUB_URL": "http://rsshub:1200",
}
TITLE = "Les LLM open source rattrapent les modèles fermés"


class FakeApis:
    def __init__(
        self,
        fail_ids: frozenset[str] = frozenset(),
        broken_accounts: frozenset[str] = frozenset(),
        fail_status: int = 422,
        balance_status: int = 200,
    ):
        self.fail_ids = fail_ids
        self.balance_status = balance_status
        self.fail_status = fail_status
        self.broken_accounts = broken_accounts
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "rsshub":
            broken = request.url.path.rsplit("/", 1)[-1] in self.broken_accounts
            return httpx.Response(503 if broken else 200, json=FIXTURE)
        if request.url.path == "/user/balance":
            return httpx.Response(self.balance_status, json=BALANCE)
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, headers=GROQ_TRANSCRIPTION["headers"], json=GROQ_TRANSCRIPTION["body"])
        body = json.loads(request.content)
        if any(i in body["messages"][1]["content"] for i in self.fail_ids):
            return httpx.Response(self.fail_status)
        return httpx.Response(200, headers=DEEPSEEK_CHAT["headers"], json=DEEPSEEK_CHAT["body"])


def run(tmp_path: Path, apis: FakeApis, **env: str) -> Path:
    cfg = config.load(PIPELINE_ENV | {"DATA_DIR": str(tmp_path)} | env)
    db = store.connect(tmp_path / "posts.db")
    feeds = tmp_path / "www" / "feeds"
    feeds.mkdir(parents=True, exist_ok=True)
    with httpx.Client(transport=httpx.MockTransport(apis)) as client:
        main.run_cycle(cfg, client, db, feeds)
    return feeds
