# 磁带恢复控制台（Tape Recovery Console）

一个 Flask 恢复页，演示"只有一台磁带机、从多卷备份按顺序取回文件"的场景。
仓库附带本地 TAR 模拟磁带，并内置**退库盘点**场景：盒上卷号可能贴反、同一卷可能重复出现在两个盒，控制台通过整卷 SHA-256 对照原清单认卷。

## 业务模型

- 一次只挂载一卷磁带；挂载后磁带机只能从**当前位置向卷尾**读取，不能回退。
- 卸载后重新挂载同一卷，读头回到**卷首**；每次挂载都计入挂载次数。
- 网页上最多选择 **8 个文件**，并排定**交付顺序**（选中顺序，可上下调整）。
- 用户为两个资源各设上限：
  - **挂载次数上限**（`max_mounts`）
  - **暂存字节上限**（`staging_limit`）
- 一个文件必须**完整读入暂存**后才能交付；按交付顺序交付后立即释放其暂存占用。
- 求解器在两项上限内寻找恢复方案：优先最少挂载次数，其次最低峰值暂存。
- 找不到方案时明确提示无解，并给出调整建议（最小暂存、不同暂存下的最少挂载数）。
- 可模拟"文件读到一半出错"：该轮立即停止，仅**已交付**的文件开放下载。

## 退库盘点：盒号对照原卷

磁带送回库房时，盒上的卷号（贴在盒上的标签，本演示用 **TAR 文件名当盒号**）可能贴反。恢复页顶部的 **1 · 磁带盘点** 面板负责认卷：

1. 盘点时枚举卷目录下全部 `*.tar` 盒文件，逐盒读取**实际内容**计算整卷 SHA-256。
2. 用该哈希对照 `manifest.json`（原清单，记录每个原卷的规范整卷哈希与成员布局），认出盒里真正装的是哪个**原卷号**。
3. 盘点表逐盒列出：盒号、实际整卷 SHA-256（可悬停看全值）、认出的原卷号与名称、状态、盘点时间、重扫按钮。状态徽标：
   - `认卷一致`：盒号（文件名去 `.tar`）就是原卷号且内容匹配；
   - `贴反`：盒号本身是一个原卷号，但内容哈希对应**另一个**原卷（如 `tape-a.tar` 里装的是 B 卷）；
   - `重复`：同一原卷被两个或更多盒的哈希命中；
   - `未知盒`：整卷哈希不在原清单中（如 `tape-x.tar`）；
   - `需重查`：扫描期间发现文件被替换，或受理恢复时发现盒内已换成另一卷，旧结论已作废。
4. **重复卷暂不开放恢复**：同一原卷出现在两个盒时，该卷的文件在选择面板中锁定，`/api/run` 返回 `409 volume_duplicate`。
5. 其余唯一认出的卷**沿用原文件标识**（仍是 `tape-a:atlas/design.md` 这类 ID），但方案与执行都从盘点确认的**实际所在盒**读取（执行步骤会标注 `box_id`）。
6. 盘点结论保存在进程内存中，**保留到本次进程结束**；刷新页面或重新打开仍在。增量盘点时，已认出且内容未变的盒照常可恢复（只扫一个盒也能恢复它对应原卷的文件）。
7. 换盒检测有两道闸：
   - **扫描中**：扫描前后比对文件指纹（inode / mtime / 大小），读取过程中被替换则该盒判为 `需重查`，旧结论立即移除，接口返回 `box_changed_during_scan`；
   - **受理执行时**：`/api/run` 对每个涉及的盒重新计算整卷 SHA-256 并与盘点结论比对；不一致即返回 `409 box_swapped`，提示重查该盒、说明当前内容对应哪个原卷，且**不会用旧结论挂载**；只作废这一个盒，其他盒照常可用。前端收到该错误会自动刷新盘点表与卷卡片。

### 随仓库附带的贴反 / 重复样例

交付的 `volumes/` 就是盘点演练场景（`manifest.json` 带 `inventory_mode: true`）：

| 盒号（TAR 文件名） | 实际内容（整卷哈希对应） | 情形 |
| --- | --- | --- |
| `tape-a.tar` | 原卷 `tape-b`（B 卷 · ATLAS 模型备份） | 贴反 |
| `tape-b.tar` | 原卷 `tape-a`（A 卷 · ATLAS 设计备份） | 贴反 |
| `tape-c.tar` | 原卷 `tape-c`（C 卷 · 报告与照片备份） | 标签正确 |
| `tape-d.tar` | 原卷 `tape-c` | 重复：C 卷同时在 c、d 两盒 |
| `tape-x.tar` | 清单外的未知 TAR | 未知盒 |

因此全盘盘点后：A 卷从 `tape-b.tar` 恢复、B 卷从 `tape-a.tar` 恢复；C 卷因重复锁定；`tape-x.tar` 标未知。

### 用替换 TAR 模拟换盒

Compose 把宿主机 `./volumes` 以只读方式绑定挂载进容器，所以**在宿主机替换 TAR 文件，容器内立即看到新内容**（容器内只读不影响宿主机写入）。例如：

```bash
# 把 tape-b 盒（盘点确认装着 A 卷）换成 C 卷内容
cp volumes/tape-c.tar volumes/tape-b.tar
# 方式一：页面盘点表中点 tape-b.tar 行的“重扫”
# 方式二：直接尝试恢复 A 卷文件 -> 接口返回 409 box_swapped，提示重查 tape-b.tar
# 也可以用辅助脚本（等价于 cp / mv 替换）：
python3 scripts/simulate_box_swap.py replace volumes tape-b.tar --with volumes/tape-c.tar
python3 scripts/simulate_box_swap.py exchange volumes tape-a.tar tape-b.tar
```

恢复原样可重新生成标准样例并拷回：

```bash
python3 scripts/build_sample_volumes.py --scenario canonical /tmp/canon
cp /tmp/canon/tape-a.tar volumes/tape-b.tar   # tape-b 盒原本装 A 卷
```

> 注意：在交付目录里做换盒实验会改动样例文件；建议复制一份 `volumes/` 到临时目录，用 `VOLUMES_DIR=/tmp/xxx python3 -m gunicorn wsgi:app`（或临时改 compose 挂载）做实验。

### 盘点相关 HTTP 接口

- `GET /api/inventory`：返回当前进程的盘点快照（各盒状态、原卷→实际盒解析、重复卷列表、告警）。
- `POST /api/inventory/scan`：请求体 `{}` 全盘扫描所有 `*.tar`；`{"box_id": "tape-a.tar"}` 只扫一个盒。单盒扫描遇到扫描中换盒返回 `409 box_changed_during_scan`（响应带最新 `snapshot`）。
- `POST /api/run`：受理时先做盘点解析与盒内容复核；`409` 的 `reason` 取值：`volume_duplicate` / `box_rescan_required` / `volume_not_inventory` / `box_swapped` / `box_unreadable`，并带 `rescan_boxes`。

未做过任何盘点扫描时，应用退回旧的清单布局（按 `manifest.json` 的 `tar_file` 读取），原有工作流与测试保持不变。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000 ，先在顶部“磁带盘点”点“开始全盘盘点”
```

`PORT` 环境变量可改宿主机端口：`PORT=9000 docker compose up --build`。

镜像以非 root 用户运行，根文件系统只读，`volumes/` 以只读方式挂载（宿主机仍可替换其中 TAR 模拟换盒）。

## 本地运行（不使用 Docker）

```bash
python3 -m pip install -r requirements-dev.txt
python3 scripts/build_sample_volumes.py            # 生成标准三卷 volumes/*.tar + manifest.json
# 或生成贴反/重复/未知的盘点演练样例（即仓库当前附带的 volumes/）：
python3 scripts/build_sample_volumes.py --scenario inventory volumes
python3 -m gunicorn --bind 0.0.0.0:8000 wsgi:app
# 或开发模式：FLASK_APP=wsgi:app flask run
# 指定其他卷目录做换盒实验：
VOLUMES_DIR=/tmp/my-volumes python3 -m gunicorn --bind 0.0.0.0:8000 wsgi:app
```

## 测试

```bash
python3 -m pytest tests/ -q
```

测试覆盖：

- 求解器与**暴力穷举**在 25 组随机小实例上对拍（最少挂载次数完全一致）；
- 前向读取、暂存上限、挂载上限等约束校验；
- 执行器：逐块读取、SHA-256 校验、故障注入、只交付已读全的文件；
- HTTP 接口：参数校验、无解提示、下载权限（未交付文件返回 403）；
- 盘点（`tests/test_inventory.py`，13 项）：贴反对认卷、重复卷锁定、未知盒、
  部分扫描即可恢复已认卷、从实际盒恢复并逐文件校验 SHA、受理时换盒 409 与
  单盒失效/其他盒可用、重扫后恢复、扫描中替换的守卫（含 monkeypatch 确定性
  用例）、路径越界拒绝、进程内结果持久化、执行器盒路径覆盖契约。

## 目录结构

```
app/
  solver.py        # 精确调度搜索（Dijkstra，字典序：挂载次数 → 峰值暂存）
  catalog.py       # 原清单加载与 TAR 校验（支持 inventory_mode 盘点清单）
  inventory.py     # 盒盘点：整卷 SHA-256 认卷、重复/未知/贴反、换盒守卫与进程内存储
  executor.py      # 按计划回放：挂载 / 前向读取 / 交付 / 故障注入（支持实际盒路径）
  __init__.py      # Flask 应用、恢复路由与 /api/inventory* 路由
  templates/      # 页面模板（含盘点面板）
  static/          # 样式、app.js（恢复流程）、inventory.js（盘点面板）
scripts/
  build_sample_volumes.py   # 生成确定性样例：canonical 标准三卷 / inventory 贴反重复场景
  simulate_box_swap.py       # 宿主机替换/交换盒 TAR，模拟换盒
volumes/        # 交付的盘点样例：tape-a/b（贴反）、tape-c/tape-d（重复 C）、tape-x（未知）+ manifest.json
tests/          # pytest 测试（含 test_inventory.py）
```
