import json
import sys
from time import perf_counter
from urllib.parse import urlparse
from urllib.request import Request, urlopen


def verify(base):
    samples = []

    def request(path, data=None):
        body = json.dumps(data).encode() if data is not None else None
        started = perf_counter()
        with urlopen(Request(base + path, body, {"Content-Type": "application/json"}), timeout=20) as response:
            raw = response.read()
        return json.loads(raw), len(raw), round((perf_counter() - started) * 1000)

    def snapshot(query=""):
        state, size, elapsed = request("/api/observe" + query)
        assert "image" not in state and "screenshot" not in state
        samples.append({"bytes": size, "ms": elapsed})
        return state

    def target(state, name):
        matches = [item for item in state["elements"] if item["name"] == name]
        assert len(matches) == 1, (name, state)
        return matches[0]

    def act(state, action, name=None, **extra):
        data = {"action": action, **extra}
        if state:
            data["snapshot_id"] = state["snapshot_id"]
        if name:
            data["element"] = target(state, name)["id"]
        response, _, _ = request("/api/act", data)
        return response

    def step(state, action, name=None, **extra):
        result = act(state, action, name, **extra)
        assert result["ok"], result
        assert "image" not in result["snapshot"]
        return result["snapshot"]

    state = step(None, "navigate", url=base + "/demo")
    name = "Проверка DOM"
    state = snapshot("?query=%D0%98%D0%BC%D1%8F")
    assert [item["name"] for item in state["elements"]] == ["Имя"]
    filled = step(state, "fill", "Имя", value=name)
    stale = act(state, "fill", "Имя", value="Старый снимок")
    assert not stale["ok"] and stale["error"]["code"] == "stale_snapshot", stale
    current = stale["snapshot"]
    password = "verification-only-secret"
    current = step(current, "fill", "Пароль для проверки маскировки", value=password)
    assert password not in json.dumps(current)
    current = step(current, "select", "Тип заявки", value="consultation")
    current = step(current, "click", "Открыть подтверждение")
    assert current["dialog"] == "Подтверждение заявки", current
    assert target(current, "Сохранить заявку")["actionable"]
    assert all(item["name"] != "Открыть подтверждение" for item in current["elements"])
    current = step(current, "click", "Сохранить заявку")
    assert f"Заявка сохранена: {name} · Консультация" in current["messages"], current
    current = step(current, "navigate", url=base + "/demo")
    assert f"Заявка сохранена: {name} · Консультация" in current["messages"], current
    reloaded = snapshot()
    assert reloaded["snapshot_id"] > filled["snapshot_id"]
    with urlopen(base + "/api/screenshot", timeout=10) as response:
        assert response.headers.get_content_type() == "image/jpeg"
        screenshot_size = len(response.read())
    print(json.dumps({"saved_after_reopen": True, "stale_reference_refused": True,
                      "dialog_scope": True, "secret_excluded": True,
                      "observe_samples": samples, "screenshot_bytes": screenshot_size}, ensure_ascii=False))


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8091"
    assert urlparse(base_url).hostname in {"127.0.0.1", "localhost"}
    verify(base_url.rstrip("/"))
