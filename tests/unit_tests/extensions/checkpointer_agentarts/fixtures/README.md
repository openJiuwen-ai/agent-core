# e2e 捕获行快照

`e2e_captured_rows.json` 保存了 2026-12-25 云端测试的 3 个会话、14 帧数据。
快照已离线转换为 `openjiuwen/v1` 的 `standard` 布局，保留原生帧内容。
codec 单元测试直接导入 `../fixtures_rows.py` 中的 `CAPTURED_SESSIONS`。
更新 JSON 后，在本目录执行以下命令，同步更新纯数据模块。

```sh
python - <<'PY'
import json
from pathlib import Path

data = json.loads(Path("e2e_captured_rows.json").read_text(encoding="utf-8"))
module = Path("../fixtures_rows.py")
header = module.read_text(encoding="utf-8").split("CAPTURED_SESSIONS =", 1)[0]
module.write_text(
    header + f"CAPTURED_SESSIONS = {data['sessions']!r}\n\nSOURCE_NOTE = {data['_source']!r}\n",
    encoding="utf-8",
)
PY
```

带 TCP 的 engine/checkpointer 测试在
`tests/integration_tests/extensions/`（localhost 模拟服务），真实云端在线验证
在 jiuwenswarm `tests/system_tests/`。
