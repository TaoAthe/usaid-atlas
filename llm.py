"""
USAID Atlas - one place that talks to language models.

Model references look like:
    ollama/qwen3.5:latest          a local Ollama model
    ollama/glm-5.2:cloud           an Ollama cloud model (runs through your local Ollama, signed in)
    <provider>/<model>             any OpenAI-compatible service listed in config.json "providers"
                                   e.g. lmstudio/qwen2.5-14b-instruct, openrouter/anthropic/claude-sonnet
    openai/<model>                 ChatGPT models via the OpenAI API (bring your own key)
    anthropic/<model>              Claude models via the Anthropic API (bring your own key)

API keys (BYOK) are entered in the app's Models dialog and saved only in your local config.json
(never committed), or read from the environment: OPENAI_API_KEY, ANTHROPIC_API_KEY.

Embeddings are always local Ollama (config "embed_model"), so the index never changes under you.
Standard library only.
"""
import json, os, urllib.request, urllib.error

ATLAS = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ATLAS, "config.json")
UA = "usaid-atlas/1.0 (+local research tool)"

DEFAULT_CONFIG = {
    "ollama_url": "http://localhost:11434",
    "embed_model": "nomic-embed-text:latest",
    "models": {"summary": "ollama/qwen3.5:latest", "ask": "ollama/qwen3.5:latest"},
    "providers": {
        "lmstudio":   {"base_url": "http://localhost:1234/v1", "api_key": "", "enabled": False},
        "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key": "", "enabled": False},
        "gonkarouter": {"base_url": "https://api.gonkarouter.io/v1", "api_key": "",
                        "api_key_env": "GONKA_ROUTER_API_KEY", "enabled": True},
        "openai":     {"label": "ChatGPT (OpenAI)", "type": "openai", "base_url": "https://api.openai.com/v1",
                       "api_key": "", "api_key_env": "OPENAI_API_KEY", "enabled": False, "byok": True},
        "anthropic":  {"label": "Claude (Anthropic)", "type": "anthropic", "base_url": "https://api.anthropic.com/v1",
                       "api_key": "", "api_key_env": "ANTHROPIC_API_KEY", "enabled": False, "byok": True},
    },
    "num_ctx": 8192,
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            user = json.load(f)
        for k, v in user.items():
            if k == "providers" and isinstance(v, dict):
                for pn, pv in v.items():
                    cfg[k].setdefault(pn, {}).update(pv)
            elif isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def save_config(cfg):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def _key(p):
    """API key from config, or from the environment variable named in api_key_env.
    On Windows also reads the saved User/System variable directly, so a key set after
    this program started is still found."""
    if p.get("api_key"):
        return p["api_key"]
    name = p.get("api_key_env", "")
    if not name:
        return ""
    v = os.environ.get(name, "")
    if not v and os.name == "nt":
        import winreg
        for hive, path in ((winreg.HKEY_CURRENT_USER, "Environment"),
                           (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(hive, path) as k:
                    v = winreg.QueryValueEx(k, name)[0]
                    if v:
                        break
            except OSError:
                pass
    return v


ANTHROPIC_VERSION = "2023-06-01"
# Chat-capable OpenAI model families; the /models list also holds embedding, audio, image models.
_OPENAI_CHAT = ("gpt-", "o1", "o3", "o4", "o5", "chatgpt")
_OPENAI_SKIP = ("embedding", "whisper", "tts", "dall-e", "image", "audio", "realtime", "transcribe",
                "moderation", "search", "instruct", "davinci", "babbage")


def _headers(p):
    k = _key(p)
    if not k:
        return {}
    if p.get("type") == "anthropic":
        return {"x-api-key": k, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": f"Bearer {k}"}


def mask(k):
    return "" if not k else ("•" * 6 + k[-4:] if len(k) > 8 else "•" * len(k))


def provider_status(cfg=None):
    """For the BYOK section of the Models dialog; never returns a full key."""
    cfg = cfg or load_config()
    out = []
    for pname, p in cfg.get("providers", {}).items():
        if not p.get("byok"):
            continue
        saved = p.get("api_key", "")
        out.append(dict(name=pname, label=p.get("label", pname), enabled=bool(p.get("enabled")),
                        key_saved=mask(saved), key_from_env=(not saved and bool(_key(p))),
                        env=p.get("api_key_env", "")))
    return out


def set_provider(cfg, name, api_key=None, enabled=None, clear=False):
    p = cfg["providers"][name]
    if clear:
        p["api_key"] = ""
    elif api_key:
        p["api_key"] = api_key.strip()
    if enabled is not None:
        p["enabled"] = bool(enabled)
    return cfg


def test_provider(name, cfg=None):
    """Quick key check: list the provider's models. Returns (ok, message)."""
    cfg = cfg or load_config()
    p = cfg["providers"][name]
    if not _key(p):
        return False, "No API key entered."
    try:
        n = len(_provider_models(p))
        return True, f"Key works: {n} chat models available."
    except urllib.error.HTTPError as e:
        return False, f"Rejected ({e.code}): check the key."
    except Exception as e:
        return False, f"Could not reach {p['base_url']}: {e}"


def _provider_models(p):
    base = p["base_url"].rstrip("/")
    hdr = _headers(p)
    if p.get("type") == "anthropic":
        ids, after = [], None
        while True:
            url = base + "/models?limit=100" + (f"&after_id={after}" if after else "")
            r = _get(url, hdr)
            ids += [m["id"] for m in r.get("data", [])]
            if not r.get("has_more"):
                return ids
            after = r.get("last_id")
    ids = [m["id"] for m in _get(base + "/models", hdr).get("data", [])]
    if p.get("type") == "openai":
        ids = sorted(i for i in ids if i.startswith(_OPENAI_CHAT) and not any(x in i for x in _OPENAI_SKIP))
    return ids


def _post(url, body, headers=None, timeout=600):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


# ------------------------------------------------------------ listing
def list_models(cfg=None):
    """[{ref, provider, name, where}] for the picker. Unreachable providers are skipped."""
    cfg = cfg or load_config()
    out = []
    try:
        for m in _get(cfg["ollama_url"] + "/api/tags")["models"]:
            name = m["name"]
            if "embed" in name.lower():
                continue
            out.append(dict(ref=f"ollama/{name}", provider="ollama", name=name,
                            where="cloud" if name.endswith("cloud") or not m.get("size") else "local",
                            size_gb=round((m.get("size") or 0) / 1e9, 1)))
    except Exception as e:
        out.append(dict(ref="", provider="ollama", name=f"(Ollama not reachable: {e})", where="error"))
    for pname, p in cfg.get("providers", {}).items():
        if not p.get("enabled"):
            continue
        if p.get("api_key_env") and not _key(p) and not p.get("byok"):
            continue                                # key-based service with no key set: stay quiet
        if p.get("byok") and not _key(p):
            out.append(dict(ref="", provider=pname, name=f"({p.get('label', pname)} is on but has no API key)", where="error"))
            continue
        try:
            for mid in _provider_models(p):
                out.append(dict(ref=f"{pname}/{mid}", provider=pname, name=mid, where="remote"))
        except Exception as e:
            out.append(dict(ref="", provider=pname, name=f"({pname} not reachable: {e})", where="error"))
    return out


# --------------------------------------------------------------- chat
def chat(ref, messages, cfg=None, temperature=0.2, max_tokens=600):
    """Send chat messages to the model named by ref; returns the reply text."""
    cfg = cfg or load_config()
    provider, _, model = ref.partition("/")
    if provider == "ollama":
        body = dict(model=model, messages=messages, stream=False, think=False,
                    options=dict(temperature=temperature, num_ctx=cfg.get("num_ctx", 8192), num_predict=max_tokens))
        try:
            r = _post(cfg["ollama_url"] + "/api/chat", body)
        except urllib.error.HTTPError as e:
            if e.code == 400:                       # model without a thinking switch
                body.pop("think", None)
                r = _post(cfg["ollama_url"] + "/api/chat", body)
            else:
                raise
        text = r["message"]["content"]
    elif cfg["providers"][provider].get("type") == "anthropic":
        p = cfg["providers"][provider]
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        msgs = [m for m in messages if m["role"] != "system"]
        body = dict(model=model, messages=msgs, max_tokens=max(max_tokens, 1024), temperature=temperature)
        if system:
            body["system"] = system
        try:
            r = _post(p["base_url"].rstrip("/") + "/messages", body, _headers(p))
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            body.pop("temperature", None)           # some models only take their default sampling
            r = _post(p["base_url"].rstrip("/") + "/messages", body, _headers(p))
        text = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text")
    else:
        p = cfg["providers"][provider]
        hdr = _headers(p)
        # reasoning models spend tokens thinking first; give room and retry once if the answer came back empty
        for budget in (max(max_tokens, 2000), 6000):
            body = dict(model=model, messages=messages, temperature=temperature, max_tokens=budget)
            if p.get("type") == "openai":           # current OpenAI models want max_completion_tokens,
                body.pop("max_tokens")              # and reasoning models accept only the default temperature
                body["max_completion_tokens"] = budget
                if model.startswith(("o", "gpt-5")):
                    body.pop("temperature")
            r = _post(p["base_url"].rstrip("/") + "/chat/completions", body, hdr)
            text = (r["choices"][0]["message"].get("content") or "")
            if text.strip():
                break
    if "</think>" in text:                          # strip any leaked reasoning
        text = text.split("</think>", 1)[1]
    return text.strip()


# ---------------------------------------------------------- embedding
def embed(texts, kind="document", cfg=None):
    """Local nomic-embed-text. kind = 'document' for stored text, 'query' for search questions."""
    cfg = cfg or load_config()
    prefix = "search_query: " if kind == "query" else "search_document: "
    r = _post(cfg["ollama_url"] + "/api/embed",
              dict(model=cfg["embed_model"], input=[prefix + t for t in texts], truncate=True,
                   options=dict(num_ctx=2048)))
    return r["embeddings"]
