# AGY Cockpit

- 本仓为 `agy-cockpit` 唯一源码仓；新增逻辑放独立叶子模块，历史大文件仅做浅层接线（行数、DAG、`WATCHED_PY_FILES`、策略路径、测试禁 `sleep` 及路径门禁均由测试强制校验）。
- 测试：`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s sidecars/cockpit -p "test_*.py"` 与 `PYTHONDONTWRITEBYTECODE=1 python3 -B runtime/tests/run_all.py`
- 发布：`./install.sh`（单向同步插件，不动 `sidecar_data/`）
