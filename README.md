# TTFCompletion · 字体补全工具

一个带前后端的 Web 工具：上传字体后，程序将其与 **SIMSUN.TTC（宋体）** 逐字比对，
自动找出导入字体中**缺失**或**空字形**的字符，并用宋体的字形把这些字符补全，
生成一个字符更完整的字体文件供下载。

> 典型用途：某些「空心字」「艺术字」字体只收录了少量汉字，用它做排版时会缺字。
> 本工具可以用宋体把缺失的汉字补齐。

---

## 功能特性

- 📤 **拖拽上传** TrueType 字体（`.ttf` / `.ttc`）。
- 🔍 **逐字比对**：同时统计「字符映射缺失」和「映射到空字形」两种缺失情况。
- 📊 **可视化报告**：SIMSUN 收录字数、导入字体可显示字数、缺失字数、覆盖率，以及缺失字符明细（可分页浏览 / 导出清单）。
- ✨ **一键补全**：用 SIMSUN.TTC 的字形补全缺失字符（自动处理 unitsPerEm 缩放），生成可下载的新字体。
- 🖼️ **效果预览**：输入任意文字，对比「原字体」与「补全后」的渲染效果。
- ⚙️ **异步任务**：分析 / 补全在后台线程执行，前端通过进度条实时展示进度。

## 技术架构

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.11 · FastAPI · Uvicorn |
| 字体处理 | [fontTools](https://github.com/fonttools/fonttools)（glyf 字形复制、cmap/hmtx/maxp 重建、UPM 缩放） |
| 预览渲染 | Pillow（FreeType）|
| 前端 | 原生 HTML / CSS / JavaScript（单页，无需构建） |
| 部署 | Docker + Docker Compose |

## 目录结构

```
TTFCompletion/
├── backend/
│   ├── app/
│   │   ├── main.py          # FastAPI 接口 + 异步任务
│   │   ├── fontcore.py      # 字体比对 / 补全 / 预览核心逻辑
│   │   └── static/
│   │       └── index.html   # 前端单页
│   └── requirements.txt
├── data/                    # 运行时数据（SIMSUN.TTC、上传/输出字体）—— 已被 .gitignore
├── Dockerfile
├── docker-compose.yml
└── README.md
```

## 补全原理

1. 读取导入字体与 SIMSUN.TTC 的 `cmap`，并检查每个字形是否真的含有可绘制轮廓
   （排除「映射存在但字形为空」的情况）。
2. 缺失字符 = `SIMSUN 可显示 − 导入字体可显示`（含未收录 + 空字形两类）。
3. 由于两字体都是 TrueType `glyf` 轮廓、且宋体字形均为简单字形（无复合），
   直接把宋体对应字形复制进导入字体：
   - 按 `unitsPerEm` 比例缩放坐标与字宽（宋体为 256，很多字体为 1024）；
   - 丢弃源字形的 hinting，避免跨字体 cvt/fpgm 错配；
   - 重建 `cmap`（format 4 + format 12）、`maxp`、`hhea`、`post` 等表。
4. 输出新的 `.ttf` 字体。

> 同时对部分「计数器不一致」的字体（`loca` / `hhea` 与 `maxp` 不符）做了自动修复，
> 以便正常解析。

## 本地开发

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 需要把 SIMSUN.TTC 放到 data/ 目录
mkdir -p ../data && cp /path/to/SIMSUN.TTC ../data/

DATA_DIR=../data SIMSUN_PATH=../data/SIMSUN.TTC \
  uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

浏览器打开 `http://localhost:8000/`。

## Docker 部署（推荐）

前置条件：目标机器已安装 Docker 与 Docker Compose，且 `data/SIMSUN.TTC` 已就位。

```bash
# 1. 放置参考字体（不随仓库分发，详见下方版权说明）
mkdir -p data
cp /path/to/SIMSUN.TTC data/SIMSUN.TTC

# 2. 构建并启动
docker compose up -d --build

# 3. 查看状态
docker compose ps
docker compose logs -f
```

访问：**`http://<服务器IP>:11075/`**（容器内 8000 端口映射到宿主 11075）。

停止 / 更新：

```bash
docker compose down
docker compose up -d --build
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/info` | 服务与参考字体信息 |
| POST | `/api/upload` | 上传字体（multipart `file`），返回 `font_id` |
| POST | `/api/analyze/{font_id}` | 启动分析任务，返回 `job_id` |
| POST | `/api/complete/{font_id}` | 启动补全任务，返回 `job_id` |
| GET | `/api/jobs/{job_id}` | 查询任务状态 / 进度 / 结果 |
| GET | `/api/missing/{font_id}?offset=&limit=` | 分页获取缺失字符 |
| GET | `/api/missing/{font_id}/download` | 下载缺失字符清单（txt） |
| GET | `/api/download/{font_id}` | 下载补全后的字体 |
| GET | `/api/preview/{font_id}?kind=orig\|done&text=&size=` | 渲染预览 PNG |

## 版权说明

`SIMSUN.TTC`（宋体 / SimSun）为 Microsoft 拥有的商业字体，**不在本仓库中分发**。
使用时请自行准备该文件并放置于 `data/SIMSUN.TTC`，并确保你对它的使用符合相关授权。
补全生成的字体仅供个人字体修复等合法场景使用。

## License

本项目代码以 MIT License 发布。
